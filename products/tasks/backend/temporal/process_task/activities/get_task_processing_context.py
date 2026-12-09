import json
import hashlib
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist

import posthoganalytics
from posthoganalytics.types import FlagsAndPayloads
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.models.integration.codex import CodexUserIntegration
from posthog.temporal.common.utils import asyncify, close_db_connections

from products.context_layer.backend.facade import api as context_layer_facade
from products.tasks.backend.constants import (
    AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG,
    AGENT_OTEL_TELEMETRY_STATE_KEY,
    AGENT_SERVER_SHADOW_FEATURE_FLAG,
    BENJAMIN_FEATURE_FLAG,
    CODEX_SUBSCRIPTION_EGRESS_DOMAINS,
    DEFAULT_RESUME_SNAPSHOT_TTL_DAYS,
    DESKTOP_WORKSPACE_WARM_FEATURE_FLAG,
    DEV_STACK_IMAGE_NAME,
    DEV_STACK_PREVIEW_FEATURE_FLAG,
    HOGLAND_HOTPLUG_GOLDEN_FEATURE_FLAG,
    HOGLAND_SANDBOX_FEATURE_FLAG,
    MODAL_VM_SANDBOX_FEATURE_FLAG,
    OVERLAP_CLONE_BOOT_FEATURE_FLAG,
    PERSIST_AGENT_MEMORY_FEATURE_FLAG,
    PI_ACP_FEATURE_FLAG,
    PR_LOOP_ENABLED_STATE_KEY,
    RTK_DISABLED_FEATURE_FLAG,
    SUBSCRIPTION_PLAN_NAMES,
    is_same_run_resume_state,
    vm_sandbox_allowed_origin_products,
    vm_sandbox_default_base_origin_products,
    vm_sandbox_default_custom_image,
    vm_sandbox_origin_in_rollout,
    vm_sandbox_origin_rollout_percentages,
)
from products.tasks.backend.exceptions import (
    GitHubRateLimitedError,
    ProcessTaskFatalError,
    ProcessTaskTransientError,
    SandboxNetworkPolicyError,
    TaskInvalidStateError,
    TaskRunEnrollmentUnavailableError,
    TaskRunNotReadyError,
)
from products.tasks.backend.facade.api import ensure_task_run_session
from products.tasks.backend.facade.profiles import NetworkAccess, NetworkPolicy
from products.tasks.backend.feature_flags import own_subscription_cloud_enabled
from products.tasks.backend.github_api_resume import GitHubApiResumeUnavailable
from products.tasks.backend.logic.model_access import ModelAccess, resolve_model_access
from products.tasks.backend.logic.services.agent_egress_enrollment import (
    AgentEgressEnrollmentConfig,
    AgentEgressScoutCohort,
)
from products.tasks.backend.logic.services.agent_egress_git import git_read_repositories, validate_git_read_repositories
from products.tasks.backend.logic.services.agent_egress_probe import AgentEgressProbeConfig
from products.tasks.backend.logic.services.agent_instructions import (
    agent_instructions_state_update,
    receives_agent_memory,
)
from products.tasks.backend.logic.services.agentsh import (
    _get_debug_only_domains,
    _get_debug_only_ports,
    enforced_egress_domains,
)
from products.tasks.backend.logic.services.desktop_gateway_token import POSTHOG_CODE_PRODUCT
from products.tasks.backend.logic.services.gateway_model_pin import model_allowed_by_product_pin
from products.tasks.backend.logic.services.network_policy import (
    EffectiveNetworkPolicy,
    NetworkPolicyValidationError,
    compile_network_policy,
)
from products.tasks.backend.logic.services.sandbox import SandboxTemplate, is_public_sandbox_repo
from products.tasks.backend.logic.services.sandbox_config import (
    MAX_SANDBOX_CPU_CORES,
    MAX_SANDBOX_MEMORY_GB,
    MAX_SANDBOX_TTL_SECONDS,
)
from products.tasks.backend.logic.services.store_skills import disabled_store_skills_state, resolve_store_skills_state
from products.tasks.backend.logic.stream.redis_stream import get_task_run_stream_generation
from products.tasks.backend.models import SandboxCustomImage, SandboxEnvironment, Task, TaskRun
from products.tasks.backend.redis import run_uses_dedicated_stream
from products.tasks.backend.temporal.constants import resolve_inactivity_timeout, resolve_max_run_duration
from products.tasks.backend.temporal.metrics import StepTimer, sandbox_runtime_label
from products.tasks.backend.temporal.oauth import is_interactive_signals_run
from products.tasks.backend.temporal.observability import emit_agent_log, get_bound_logger, log_with_activity_context
from products.tasks.backend.temporal.process_task.ai_gateway_token import resolve_sandbox_ai_product
from products.tasks.backend.temporal.process_task.utils import (
    format_allowed_domains_for_log,
    get_actor_distinct_id,
    get_pr_authorship_mode,
    get_task_run_credential_user,
    is_slack_interaction_state,
    resolve_user_github_integration_for_task,
)


@frozen
class GetTaskProcessingContextInput:
    run_id: str
    create_pr: bool = True
    resumed_sandbox_id: str | None = None
    resumed_sandbox_backend: str | None = None
    stream_generation: str | None = None
    launches_agent: bool = False
    resume_agent_egress_enrollment: bool = False
    supports_agent_egress_git_reads: bool = False


@dataclass(frozen=False)
class TaskProcessingContext:
    """
    Serializable context object passed to all activities in the task processing workflow.
    Contains all the information needed to execute activities and emit logs.
    """

    task_id: str
    run_id: str
    team_id: int
    team_uuid: str
    organization_id: str
    github_integration_id: int | None
    repository: str | None
    distinct_id: str
    origin_product: str | None = None
    profile_key: str | None = None
    profile_idle_minutes: int | None = None
    profile_max_wake_minutes: int | None = None
    resume_snapshot_ttl_days: int = DEFAULT_RESUME_SNAPSHOT_TTL_DAYS
    startup_requested_at: str | None = None
    task_runtime: str = Task.Runtime.ACP
    environment: str | None = None
    github_user_integration_id: str | None = None
    repository_integration_id: int | None = None
    task_created_by_id: int | None = None
    create_pr: bool = True
    pr_loop_enabled: bool = False
    pr_babysit_enabled: bool = False
    context_layer_enabled: bool = False
    state: dict | None = None
    stream_generation: str | None = None
    _branch: str | None = None
    sandbox_environment_name: str | None = None
    allowed_domains: list[str] | None = None
    modal_domain_allowlist: list[str] | None = None
    agentsh_domain_allowlist: list[str] | None = None
    network_policy_fingerprint: str | None = None
    shared_infrastructure_egress: bool = True
    json_schema: dict | None = None
    ci_prompt: str | None = None
    # Captured at workflow start so snapshot creation is deterministic across
    # activity retries.
    use_modal_resume_snapshots: bool = True
    # Captured at workflow start so the sandbox event transport branch is
    # deterministic for the full run.
    sandbox_event_ingest_enabled: bool = False
    sandbox_rotation_enabled: bool = False
    # Captured at workflow start so telemetry env injection (and the run-log mirror,
    # which reads the same state stamp) is deterministic for the full run.
    agent_otel_telemetry_enabled: bool = False
    use_modal_vm_sandbox: bool = False
    use_modal_network_allowlist: bool = False
    # Burstable by default; the per-run state can opt out to pin a fixed-size box
    # (request == limit). Captured at workflow start so it's stable across activity retries.
    burstable_sandbox_resources_enabled: bool = True
    overlap_clone_boot_enabled: bool = False
    # Captured at workflow start so the warmup decision stays stable across retries.
    desktop_workspace_warm_enabled: bool = False
    baked_repo_clone_enabled: bool = False
    agent_shadow_enabled: bool = False
    agent_egress_observation_config: str | None = None
    agent_egress_enrollment_enabled: bool = False
    agent_egress_maintain_for_run: bool = False
    agent_egress_git_reads: bool = False
    github_api_read_access_requested: bool = False
    agent_egress_github_api_reads: bool = False
    agent_proxy_keep_stream_open: bool = True  # Temporal payload compatibility
    # Set only when the run resolved to the VM runtime — custom images layer on the VM base.
    custom_image_name: str | None = None
    # rtk command-output compression is on by default (the sandbox image ships the binary).
    # The kill-switch flag wins over everything; otherwise a per-run state override
    # (the user's toggle) applies. Captured at workflow start so it's stable across retries.
    rtk_enabled: bool = True
    benjamin_enabled: bool = False
    # Captured at workflow start so the continue_as_new trigger is deterministic across replay.
    continue_as_new_enabled: bool = False
    continue_as_new_history_threshold: int = 0
    # Wall-clock cap for interactive signals-origin runs, resolved activity-side. The None
    # default is what pre-existing run histories decode, so replays schedule no new timer
    # (see .claude/rules/temporal-workflow-versioning.md, pattern 2).
    interactive_max_run_duration_seconds: int | None = None
    pi_acp_conversation_enabled: bool = False
    # Captured at workflow start; the memory persist commands are gated on it together with a patch marker.
    persist_agent_memory_enabled: bool = False
    # Which sandbox provider this run provisions on ("modal" or "hogland"). Captured at
    # workflow start and persisted into TaskRun.state at provision time, so activities
    # and out-of-band consumers route deterministically for the run's whole life.
    sandbox_backend: str = "modal"
    # When True (and sandbox_backend == "hogland"), provision from the pluggable-memory
    # golden instead of the fixed-size default: the box boots small and hot-adds guest RAM
    # up to the cap. Off by default; the pluggable golden must be baked before enabling.
    use_hogland_hotplug_golden: bool = False
    dev_stack_preview_enabled: bool = False
    claude_model_access: Literal["posthog-gateway", "own-subscription"] = "posthog-gateway"
    codex_model_access: Literal["posthog-gateway", "own-subscription"] = "posthog-gateway"
    gateway_ai_product: str | None = None

    @property
    def model_access(self) -> ModelAccess:
        return resolve_model_access(
            {
                **(self.state or {}),
                "runtime_adapter": self.runtime_adapter,
                "claude_model_access": self.claude_model_access,
                "codex_model_access": self.codex_model_access,
            }
        )

    @property
    def mode(self) -> str:
        return (self.state or {}).get("mode", "background")

    @property
    def interaction_origin(self) -> str | None:
        return (self.state or {}).get("interaction_origin")

    @property
    def slack_reply_context(self) -> bool:
        return (self.state or {}).get("slack_reply_context") is True

    @property
    def auto_publish(self) -> bool:
        """User-opted auto-publish: the agent pushes and opens a draft PR on completion."""
        return (self.state or {}).get("auto_publish") is True

    @property
    def has_github_credentials(self) -> bool:
        return self.github_integration_id is not None or self.github_user_integration_id is not None

    @property
    def has_gitlab_credentials(self) -> bool:
        return self.repository_integration_id is not None

    @property
    def repositories(self) -> list[str]:
        repositories = (self.state or {}).get("repositories")
        if isinstance(repositories, list) and all(isinstance(repository, str) for repository in repositories):
            return repositories
        return [self.repository] if self.repository else []

    @property
    def github_access_repositories(self) -> list[str]:
        """Repositories the run's GitHub token covers: the cloned ones plus any granted at creation.

        Only token minting reads this. Remote rewrites and cloning stay on ``repositories``.
        """
        access = (self.state or {}).get("github_access_repositories")
        if isinstance(access, list) and access and all(isinstance(repository, str) for repository in access):
            return access
        return self.repositories

    @property
    def github_read_access(self) -> bool:
        """Run that asked to be downscoped to a read-only GitHub token (see Task.create_and_run).

        Independent of ``repositories``: a run that pins repos still clones them, with a token
        that carries ``contents: read`` and nothing else.
        """
        return (self.state or {}).get("github_read_access") is True

    @property
    def github_token_scope(self) -> Literal["read", "push"] | None:
        scope = (self.state or {}).get("github_token_scope")
        return scope if scope in ("read", "push") else None

    @property
    def sandbox_environment_id(self) -> str | None:
        return (self.state or {}).get("sandbox_environment_id")

    @property
    def is_snapshot_resume(self) -> bool:
        state = self.state or {}
        has_resume_source = isinstance(state.get("resume_from_run_id"), str) or is_same_run_resume_state(state)
        return has_resume_source and isinstance(state.get("snapshot_external_id"), str)

    @property
    def runtime_adapter(self) -> str | None:
        value = (self.state or {}).get("runtime_adapter")
        return value if isinstance(value, str) else None

    @property
    def provider(self) -> str | None:
        value = (self.state or {}).get("provider")
        return value if isinstance(value, str) else None

    @property
    def model(self) -> str | None:
        value = (self.state or {}).get("model")
        if not isinstance(value, str):
            return None
        product = self.gateway_ai_product
        if product is None and self.origin_product == Task.OriginProduct.POSTHOG_AI:
            product = "posthog_ai"
        # posthog_code keeps an off-pin model so its refusal can tell the user to pick another.
        if product and product != POSTHOG_CODE_PRODUCT and not model_allowed_by_product_pin(product, value):
            return None
        return value

    @property
    def reasoning_effort(self) -> str | None:
        value = (self.state or {}).get("reasoning_effort")
        return value if isinstance(value, str) else None

    @property
    def service_tier(self) -> str | None:
        """OpenAI service tier for a codex run ("default" | "priority" | "flex"), or None for the
        provider default. Only the codex adapter reads it; codex drops a tier its model catalogue
        does not advertise."""
        value = (self.state or {}).get("service_tier")
        return value if isinstance(value, str) else None

    @property
    def context_window(self) -> str | None:
        value = (self.state or {}).get("context_window")
        return value if isinstance(value, str) else None

    @property
    def fast_mode(self) -> bool | None:
        value = (self.state or {}).get("fast_mode")
        return value if isinstance(value, bool) else None

    @property
    def initial_permission_mode(self) -> str | None:
        value = (self.state or {}).get("initial_permission_mode")
        return value if isinstance(value, str) else None

    @property
    def run_source(self) -> str | None:
        value = (self.state or {}).get("run_source")
        return value if isinstance(value, str) else None

    @property
    def wizard_config(self) -> dict | None:
        """Config for the pre-agent setup-wizard step (set at task creation); None for normal runs."""
        value = (self.state or {}).get("wizard_config")
        return value if isinstance(value, dict) else None

    def inactivity_timeout(self) -> timedelta:
        """Idle time before the workflow times the run out; longer for user-driven runs."""
        return resolve_inactivity_timeout(
            is_user_origin=self._is_user_origin(),
            origin_product=self.origin_product,
            state=self.state,
            profile_idle_minutes=self.profile_idle_minutes,
        )

    def _is_user_origin(self) -> bool:
        return Task.is_user_origin(self.origin_product)

    def max_run_duration(self) -> timedelta | None:
        """Hard wall-clock cap on total run time, or None when the run is exempt.

        Unlike the inactivity timeout, this is not reset by heartbeats, so it stops a
        wedged-but-heartbeating agent that would otherwise run forever. User-driven
        sessions can legitimately run for hours, so they are uncapped — except interactive
        signals-origin runs, whose inference is unbilled and which therefore get their own
        (longer) ceiling, resolved activity-side into the field below. Autonomous runs get
        the cap as a safety net unless the setting disables it deployment-wide. A task with
        a profile takes the exemption from the profile's `max_wake_minutes`. Its cap is the
        lower of `max_wake_minutes` and the setting.
        """
        if self.mode == "interactive" or self._exempt_from_max_run_duration():
            if self.interactive_max_run_duration_seconds:
                return timedelta(seconds=self.interactive_max_run_duration_seconds)
            return None
        cap = resolve_max_run_duration()
        if cap is None or self.profile_max_wake_minutes is None:
            return cap
        return min(cap, timedelta(minutes=self.profile_max_wake_minutes))

    def _exempt_from_max_run_duration(self) -> bool:
        if self.profile_key:
            return self.profile_max_wake_minutes is None
        return self._is_user_origin()

    def sandbox_resource_overrides(self) -> dict[str, float | int]:
        """Per-task SandboxConfig overrides (compute + TTL), clamped to server-owned bounds.
        `bool` is excluded explicitly — it's an `int` subclass and would slip through as 0/1."""
        overrides: dict[str, float | int] = {}
        state = self.state or {}
        for state_key, config_key, max_value in (
            ("sandbox_cpu_cores", "cpu_cores", MAX_SANDBOX_CPU_CORES),
            ("sandbox_memory_gb", "memory_gb", MAX_SANDBOX_MEMORY_GB),
        ):
            value = state.get(state_key)
            if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
                overrides[config_key] = float(min(value, max_value))
        ttl = state.get("sandbox_ttl_seconds")
        if isinstance(ttl, int | float) and not isinstance(ttl, bool) and ttl > 0:
            overrides["ttl_seconds"] = int(min(ttl, MAX_SANDBOX_TTL_SECONDS))
        return overrides

    def get_sandbox_environment(self):
        """Resolve the SandboxEnvironment, team-scoped and respecting privacy."""
        sandbox_environment_id = self.sandbox_environment_id
        if not sandbox_environment_id:
            return None
        return SandboxEnvironment.get_accessible_for_task(
            environment_id=sandbox_environment_id,
            team_id=self.team_id,
            task_created_by_id=self.task_created_by_id,
        )

    @property
    def branch(self) -> str | None:
        # Prefer the dedicated model field; fall back to state for backward compatibility
        if self._branch:
            return self._branch
        value = (self.state or {}).get("branch")
        return value if isinstance(value, str) else None

    @branch.setter
    def branch(self, value: str | None) -> None:
        self._branch = value

    def to_log_context(self) -> dict:
        """Return a dict suitable for structured logging."""
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "team_id": self.team_id,
            "repository": self.repository,
            "origin_product": self.origin_product,
            "runtime": sandbox_runtime_label(self.use_modal_vm_sandbox),
            "sandbox_backend": self.sandbox_backend,
            "environment": self.environment,
            "distinct_id": self.distinct_id,
            "mode": self.mode,
            "run_source": self.run_source,
            "sandbox_environment_id": self.sandbox_environment_id,
            "runtime_adapter": self.runtime_adapter,
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "service_tier": self.service_tier,
            "initial_permission_mode": self.initial_permission_mode,
        }


CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY = "custom_image_fallback_reason"

RUN_FEATURE_FLAG_KEYS: list[str] = [
    BENJAMIN_FEATURE_FLAG,
    MODAL_VM_SANDBOX_FEATURE_FLAG,
    OVERLAP_CLONE_BOOT_FEATURE_FLAG,
    DESKTOP_WORKSPACE_WARM_FEATURE_FLAG,
    AGENT_SERVER_SHADOW_FEATURE_FLAG,
    AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG,
    RTK_DISABLED_FEATURE_FLAG,
    HOGLAND_SANDBOX_FEATURE_FLAG,
    HOGLAND_HOTPLUG_GOLDEN_FEATURE_FLAG,
    DEV_STACK_PREVIEW_FEATURE_FLAG,
    PI_ACP_FEATURE_FLAG,
    PERSIST_AGENT_MEMORY_FEATURE_FLAG,
]


@StepTimer("flags")
def _fetch_run_flags(*, distinct_id: str, organization_id: str, run_id: str) -> FlagsAndPayloads:
    flags: dict[str, Any] = {}
    payloads: dict[str, Any] = {}
    try:
        for only_evaluate_locally in (True, False):
            missing_keys = [key for key in RUN_FEATURE_FLAG_KEYS if key not in flags]
            if not missing_keys:
                break
            response = posthoganalytics.get_all_flags_and_payloads(
                distinct_id,
                groups={"organization": organization_id},
                group_properties={"organization": {"id": organization_id}},
                only_evaluate_locally=only_evaluate_locally,
                flag_keys_to_evaluate=missing_keys,
            )
            flags.update(response.get("featureFlags") or {})
            payloads.update(response.get("featureFlagPayloads") or {})
    except Exception as e:
        log_with_activity_context("run_flags_fetch_failed", run_id=run_id, error=str(e))
    return {"featureFlags": flags, "featureFlagPayloads": payloads}


def _flag_enabled(flags: FlagsAndPayloads, key: str) -> bool:
    return bool((flags.get("featureFlags") or {}).get(key))


def _flag_payload(flags: FlagsAndPayloads, key: str) -> object:
    return (flags.get("featureFlagPayloads") or {}).get(key)


def _is_pi_acp_enabled(*, flags: FlagsAndPayloads) -> bool:
    return _flag_enabled(flags, PI_ACP_FEATURE_FLAG)


def _is_agent_shadow_enabled(*, flags: FlagsAndPayloads) -> bool:
    return _flag_enabled(flags, AGENT_SERVER_SHADOW_FEATURE_FLAG)


def _is_rtk_enabled(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    state: dict | None = None,
) -> bool:
    """rtk compression is on by default. The kill-switch flag wins over everything —
    a fleet-wide disable must not be pinned back on by a per-run override — and
    otherwise the per-run state override (the user's toggle in PostHog Desktop settings)
    applies. Fails open (enabled, override honored) on flag-service errors so the
    default posture is preserved."""
    disabled = _flag_enabled(flags, RTK_DISABLED_FEATURE_FLAG)

    if disabled:
        log_with_activity_context("rtk_disabled_flag_checked", run_id=run_id, rtk_enabled=False)
        return False

    state_override = (state or {}).get("rtk_enabled")
    if isinstance(state_override, bool):
        return state_override

    return True


@frozen
class _SubscriptionAdapter:
    runtime_name: str
    settings_name: str


_SUBSCRIPTION_ADAPTERS: dict[str, _SubscriptionAdapter] = {
    "claude": _SubscriptionAdapter(
        runtime_name="Claude",
        settings_name="Claude subscription settings",
    ),
    "codex": _SubscriptionAdapter(
        runtime_name="Codex",
        settings_name="ChatGPT subscription settings",
    ),
}


@StepTimer("validate_subscription")
def _ensure_subscription_allowed(
    *,
    adapter: str,
    task_runtime: str,
    distinct_id: str | None,
    organization_id: str,
    run_id: str,
) -> None:
    """Refuse a run on the owner's plan that the task runtime or the rollout does not allow.

    `resolve_model_access` has already paired the plan with the run's runtime adapter.
    """
    spec = _SUBSCRIPTION_ADAPTERS[adapter]
    plan_name = SUBSCRIPTION_PLAN_NAMES[adapter]
    if task_runtime != Task.Runtime.ACP:
        raise ProcessTaskFatalError(
            f"Your {plan_name} requires the {spec.runtime_name} runtime. Select {spec.runtime_name} and try again.",
            {"run_id": run_id},
            cause=ValueError(f"Subscription requested for a non-{spec.runtime_name} runtime"),
            capture=False,
        )
    if not own_subscription_cloud_enabled(adapter, distinct_id=distinct_id, organization_id=organization_id):
        raise ProcessTaskFatalError(
            f"Using your {plan_name} for cloud tasks is unavailable. Try again later, "
            f'or open {spec.settings_name} and turn off "Cloud tasks" to use PostHog credits.',
            {"run_id": run_id},
            cause=ValueError(f"{plan_name} rollout unavailable"),
            capture=False,
        )


def _plan_owner_distinct_id(team: Team, owner_id: int | None) -> str | None:
    """The rollout flag applies to whoever owns the plan the run bills to, not to whoever started it."""
    if owner_id is None:
        return None
    return team.all_users_with_access().filter(id=owner_id).values_list("distinct_id", flat=True).first()


@StepTimer("validate_codex_account")
def _ensure_codex_account_connected(owner_id: int | None, run_id: str) -> None:
    integration = CodexUserIntegration.for_user(owner_id) if owner_id is not None else None
    if integration is None or not integration.is_connected():
        raise ProcessTaskFatalError(
            "Your ChatGPT account is not connected. Open ChatGPT subscription settings, connect it, and try again.",
            {"run_id": run_id},
            cause=ValueError("Codex subscription requested without a connected ChatGPT account"),
            capture=False,
        )


def _is_benjamin_enabled(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    origin_product: str | None = None,
    state: dict | None = None,
) -> bool:
    run_state = state or {}
    launched_value = run_state.get("benjamin_effective")
    if isinstance(launched_value, bool):
        return launched_value

    state_override = run_state.get("benjamin_enabled")
    if isinstance(state_override, bool):
        return state_override

    fraction = _benjamin_rollout_fraction(_flag_payload(flags, BENJAMIN_FEATURE_FLAG), origin_product)

    if fraction <= 0:
        return False
    if fraction >= 1:
        return True
    bucket = int(hashlib.sha256(f"{BENJAMIN_FEATURE_FLAG}:{run_id}".encode()).hexdigest()[:16], 16) / 2**64
    return bucket < fraction


def _benjamin_rollout_fraction(payload: object, origin_product: str | None) -> float:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return 0.0
    if not isinstance(payload, dict):
        return 0.0

    origins = payload.get("origins")
    if isinstance(origins, dict) and origin_product in origins:
        return _benjamin_fraction_value(origins[origin_product])
    return _benjamin_fraction_value(payload.get("default"))


def _benjamin_fraction_value(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _is_sandbox_event_ingest_enabled(*, run_id: str, state: dict | None = None) -> bool:
    # Slack runs must stay on the relay path regardless of any
    # override: the permission auto-responder only runs in relay_sandbox_events,
    # so a legacy Slack run in ingest mode would stall forever on its first
    # gated tool call.
    if is_slack_interaction_state(state):
        return False

    state_override = (state or {}).get("sandbox_event_ingest_enabled")
    if isinstance(state_override, bool):
        log_with_activity_context(
            "sandbox_event_ingest_state_override",
            run_id=run_id,
            sandbox_event_ingest_enabled=state_override,
        )
        return state_override

    return True


@dataclass(frozen=True)
class VmSandboxDecision:
    use_vm_sandbox: bool
    # Modal image name from the flag payload that VM runs fall back to when no custom
    # image was picked. None whenever the payload was not consulted (state override,
    # flag error) or defines no default — image-builder runs must
    # keep layering on the plain VM base, never on a prebaked default.
    default_custom_image: str | None = None


def _require_template_compatible_with_custom_image(state: dict, custom_image_name: str | None, *, run_id: str) -> None:
    """A custom image is VM-only and a custom template is gVisor-only, so the two cannot compose.

    Failing here keeps the run from booting the template without the tooling the environment's
    image promised, which is what silently dropping the image would do.
    """
    requested_template = state.get("sandbox_template")
    if custom_image_name is None or requested_template in (None, SandboxTemplate.DEFAULT_BASE.value):
        return
    raise TaskInvalidStateError(
        f"Sandbox template {requested_template!r} cannot be combined with custom image {custom_image_name!r}",
        {"run_id": run_id, "sandbox_template": requested_template, "custom_image_name": custom_image_name},
        cause=ValueError("custom sandbox template with a custom image"),
    )


def _resolve_modal_vm_sandbox(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    origin_product: str | None,
    custom_image_available: bool = False,
    state: dict | None = None,
) -> VmSandboxDecision:
    requested_template = (state or {}).get("sandbox_template")
    if requested_template not in (None, SandboxTemplate.DEFAULT_BASE.value):
        # The VM image carries none of a custom template's tooling, so a rollout that names
        # the run's origin must not move it off the template it asked for.
        log_with_activity_context(
            "modal_vm_sandbox_skipped_custom_template",
            run_id=run_id,
            use_modal_vm_sandbox=False,
        )
        return VmSandboxDecision(use_vm_sandbox=False)

    # A trusted, server-set per-run override (image builders) forces the runtime
    # decision without consulting the flag; any non-bool value is ignored.
    raw_state_override = (state or {}).get("use_modal_vm_sandbox")
    state_override: bool | None = raw_state_override if isinstance(raw_state_override, bool) else None

    # Resolve the flag payload once and derive the routing config from it, skipping the
    # fetch entirely when a bool state override is present (so image-builder runs never
    # depend on the flag service):
    #   - allowed_origins: origins permitted on the VM runtime (custom images are VM-only).
    #   - default_base_origins: origins that may run on the bare VM *base* image even
    #     without a custom image — makes the VM runtime the default for standard runs.
    #   - default_custom_image: image VM runs default to when the user picked none, so
    #     org-targeted payload variants decide which default VM image an org gets.
    allowed_origins: set[str] = set()
    default_base_origins: set[str] = set()
    origin_rollout_percentages: dict[str, float] = {}
    default_custom_image: str | None = None
    if state_override is None:
        payload = _flag_payload(flags, MODAL_VM_SANDBOX_FEATURE_FLAG)
        allowed_origins = vm_sandbox_allowed_origin_products(payload)
        default_base_origins = vm_sandbox_default_base_origin_products(payload)
        origin_rollout_percentages = vm_sandbox_origin_rollout_percentages(payload)
        default_custom_image = vm_sandbox_default_custom_image(payload)

    origin_in_percentage_rollout = vm_sandbox_origin_in_rollout(origin_product, run_id, origin_rollout_percentages)
    origin_allows_default_base = origin_product in default_base_origins or origin_in_percentage_rollout

    # Custom images are VM-only, so VM historically required one. image_builder always
    # runs on VM (it builds images on that base); origins in the default-base allowlist
    # may run on the bare VM base image with no custom image at all.
    if (
        origin_product != Task.OriginProduct.IMAGE_BUILDER
        and not custom_image_available
        and not origin_allows_default_base
    ):
        log_with_activity_context(
            "modal_vm_sandbox_skipped_without_custom_image",
            run_id=run_id,
            use_modal_vm_sandbox=False,
        )
        return VmSandboxDecision(use_vm_sandbox=False)

    if state_override is not None:
        log_with_activity_context(
            "modal_vm_sandbox_state_override",
            run_id=run_id,
            use_modal_vm_sandbox=state_override,
        )
        return VmSandboxDecision(use_vm_sandbox=state_override)

    result = origin_product in allowed_origins or origin_allows_default_base
    log_with_activity_context(
        "modal_vm_sandbox_flag_checked",
        run_id=run_id,
        flag_enabled=bool(allowed_origins or default_base_origins or origin_rollout_percentages),
        origin_product=origin_product,
        allowed_origin_products=sorted(allowed_origins),
        default_base_origin_products=sorted(default_base_origins),
        origin_product_rollout_percentages=origin_rollout_percentages,
        origin_in_percentage_rollout=origin_in_percentage_rollout,
        default_custom_image=default_custom_image,
        custom_image_available=custom_image_available,
        use_modal_vm_sandbox=result,
    )
    return VmSandboxDecision(
        use_vm_sandbox=result,
        default_custom_image=default_custom_image if result else None,
    )


def _is_burstable_sandbox_resources_enabled(
    *,
    run_id: str,
    state: dict | None = None,
) -> bool:
    # Burstable by default; the per-run state can pin a fixed-size box (request == limit).
    state_override = (state or {}).get("burstable_sandbox_resources_enabled")
    if isinstance(state_override, bool):
        log_with_activity_context(
            "burstable_sandbox_resources_state_override",
            run_id=run_id,
            burstable_sandbox_resources_enabled=state_override,
        )
        return state_override
    return True


def _is_overlap_clone_boot_enabled(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    state: dict | None = None,
) -> bool:
    state_override = (state or {}).get("overlap_clone_boot_enabled")
    if isinstance(state_override, bool):
        log_with_activity_context(
            "overlap_clone_boot_state_override",
            run_id=run_id,
            overlap_clone_boot_enabled=state_override,
        )
        return state_override

    enabled = _flag_enabled(flags, OVERLAP_CLONE_BOOT_FEATURE_FLAG)

    log_with_activity_context(
        "overlap_clone_boot_flag_checked",
        run_id=run_id,
        overlap_clone_boot_enabled=enabled,
    )
    return enabled


def _is_desktop_workspace_warm_enabled(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
) -> bool:
    enabled = _flag_enabled(flags, DESKTOP_WORKSPACE_WARM_FEATURE_FLAG)

    log_with_activity_context(
        "desktop_workspace_warm_flag_checked",
        run_id=run_id,
        desktop_workspace_warm_enabled=enabled,
    )
    return enabled


def _is_dev_stack_preview_enabled(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    origin_product: str | None,
    use_modal_vm_sandbox: bool,
    custom_image_name: str | None,
    repository: str | None,
) -> bool:
    if (
        not use_modal_vm_sandbox
        or custom_image_name != DEV_STACK_IMAGE_NAME
        or origin_product != Task.OriginProduct.USER_CREATED
        or (repository or "").casefold() != "posthog/posthog"
    ):
        return False

    enabled = _flag_enabled(flags, DEV_STACK_PREVIEW_FEATURE_FLAG)

    log_with_activity_context(
        "dev_stack_preview_flag_checked",
        run_id=run_id,
        dev_stack_preview_enabled=enabled,
    )
    return enabled


def _resolve_sandbox_backend(
    *,
    flags: FlagsAndPayloads,
    run_id: str,
    state: dict | None,
    task_runtime: str,
    has_user_custom_image: bool,
) -> str:
    """Pick the sandbox provider for this run.

    Hogland only takes plain golden-template ACP runs. A user/environment custom image,
    the Pi runtime or a non-default sandbox template are hard incapabilities — hogland
    runs only its own golden, so those force Modal even with the flag on. The Modal
    VM-sandbox flag, the Modal network allowlist and the org *default* image are runtime
    preferences, not incapabilities: a run the hogland flag (or override) selects wins
    hogland over them, and the caller forces them off so the run provisions on hogland's
    golden. Egress stays enforced
    in-box by agentsh via the run's allowed_domains. Fails closed to Modal.
    """
    raw_override = (state or {}).get("sandbox_backend")
    override = raw_override if isinstance(raw_override, str) and raw_override in ("modal", "hogland") else None

    # A "modal" override is a kill switch and always wins — forcing Modal is never unsafe.
    if override == "modal":
        log_with_activity_context("sandbox_backend_state_override", run_id=run_id, sandbox_backend="modal")
        return "modal"

    # Hard gates: a "hogland" result (override OR flag) is only allowed when hogland is
    # available (US region + configured URL/token) and can actually run this run (no
    # user custom image, no Pi runtime). These sit ahead of the override so a stale or
    # forged `hogland` carried across a cloud resume can't defeat the EU guard or route
    # an incapable run to hogland.
    if not settings.HOGLAND_API_URL or not (settings.HOGLAND_API_TOKEN_FILE or settings.HOGLAND_API_TOKEN):
        return "modal"
    # Hogland runs in the US only; EU runs stay on Modal regardless of flag/override state.
    if getattr(settings, "CLOUD_DEPLOYMENT", None) == "EU":
        return "modal"
    # Hard hogland incapabilities: a user/environment custom image, the Pi runtime or a
    # non-default sandbox template cannot run on hogland's golden, so keep those on Modal
    # even when the flag is on. The org default image (default_custom_image) is NOT gated
    # here — hogland serves its golden equivalent — nor are the Modal VM-sandbox flag
    # and the Modal network allowlist; a flagged run wins hogland over all of them (the caller
    # forces them off).
    requested_template = (state or {}).get("sandbox_template")
    if requested_template not in (None, SandboxTemplate.DEFAULT_BASE.value):
        return "modal"
    if (state or {}).get("wizard_config") is not None:
        return "modal"
    if has_user_custom_image or task_runtime == Task.Runtime.PI:
        return "modal"

    # Past the gates, a "hogland" override pins the run (the canary lever), no flag eval.
    if override == "hogland":
        log_with_activity_context("sandbox_backend_state_override", run_id=run_id, sandbox_backend="hogland")
        return "hogland"

    enabled = _flag_enabled(flags, HOGLAND_SANDBOX_FEATURE_FLAG)

    log_with_activity_context(
        "hogland_sandbox_flag_checked",
        run_id=run_id,
        sandbox_backend="hogland" if enabled else "modal",
    )
    return "hogland" if enabled else "modal"


def _profile_allowed_domains(network: NetworkPolicy) -> list[str] | None:
    level = network.levels[0]
    if level == NetworkAccess.FULL:
        return None
    return SandboxEnvironment.effective_domains(
        level, network.allowed_domains, include_default_domains=network.include_default_domains
    )


def _compile_effective_network_policy(
    allowed_domains: list[str], *, shared_infrastructure: bool
) -> EffectiveNetworkPolicy:
    debug_domains = _get_debug_only_domains() if settings.DEBUG else []
    debug_ports = _get_debug_only_ports() if settings.DEBUG else []
    return compile_network_policy(
        allowed_domains,
        infrastructure_domains=enforced_egress_domains(shared_infrastructure=shared_infrastructure),
        debug_domains=debug_domains,
        debug_ports=debug_ports,
    )


def _agent_egress_eligible(context: TaskProcessingContext, *, resumed: bool, handoff: bool = False) -> bool:
    return (
        (handoff or (not resumed and not context.is_snapshot_resume))
        and context.environment == "cloud"
        and context.sandbox_backend == "modal"
        and context.use_modal_vm_sandbox
        and context.allowed_domains is None
        and context.sandbox_resource_overrides().get("memory_gb", 2) >= 2
    )


def _agent_egress_enrollment_config(
    context: TaskProcessingContext, *, flags: FlagsAndPayloads, input: GetTaskProcessingContextInput
) -> AgentEgressEnrollmentConfig | None:
    resumed = input.resumed_sandbox_id is not None
    handoff = (
        resumed
        and input.resume_agent_egress_enrollment
        and input.resumed_sandbox_id == (context.state or {}).get("sandbox_id")
        and (context.state or {}).get("sandbox_backend", "modal") == "modal"
    )
    if not _agent_egress_eligible(context, resumed=resumed, handoff=handoff) or not _flag_enabled(
        flags, AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG
    ):
        return None
    if not settings.AGENT_EGRESS_ENROLLMENT_CONFIG:
        return None
    try:
        config = AgentEgressEnrollmentConfig.load()
    except ValueError:
        get_bound_logger(run_id=context.run_id, team_id=context.team_id).warning(
            "agent_egress_enrollment_disabled", reason="invalid_configuration"
        )
        return None
    if (resumed or context.mode == "interactive") and not config.maintain_for_run:
        return None
    if config.route_git_reads and (
        not input.supports_agent_egress_git_reads
        or context.origin_product != Task.OriginProduct.SIGNALS_SCOUT
        or context.profile_key != "signals.scout_full_network"
        or not _agent_egress_git_enabled(context, config, resumed=resumed)
        or not AgentEgressScoutCohort.selects(
            _flag_payload(flags, AGENT_EGRESS_ENROLLMENT_FEATURE_FLAG),
            team_id=context.team_id,
            skill_name=(context.state or {}).get("ai_agent_name"),
            repositories=git_read_repositories(context.state or {}, context.repository),
        )
    ):
        return None
    return config


def _agent_egress_git_enabled(
    context: TaskProcessingContext, enrollment: AgentEgressEnrollmentConfig | None, *, resumed: bool
) -> bool:
    try:
        repositories = git_read_repositories(context.state or {}, context.repository)
        checkouts = (context.state or {}).get("repositories", [context.repository] if context.repository else [])
        checkouts = validate_git_read_repositories(checkouts) if checkouts != [] else ()
    except ValueError:
        return False
    return bool(
        enrollment is not None
        and enrollment.route_git_reads
        and context.github_read_access
        and {repository.lower() for repository in checkouts} <= {repository.lower() for repository in repositories}
        and all(not is_public_sandbox_repo(repository) for repository in repositories)
        and not context.has_gitlab_credentials
        and context.mode != "interactive"
        and not context.custom_image_name
        and not context.is_snapshot_resume
        and not resumed
    )


def _agent_egress_observation_config(context: TaskProcessingContext, *, resumed: bool) -> str | None:
    path = settings.AGENT_EGRESS_OBSERVATION_CONFIG
    if (
        not path
        or not settings.DEBUG
        or settings.SANDBOX_PROVIDER != "MODAL_DOCKER"
        or context.mode == "interactive"
        or not _agent_egress_eligible(context, resumed=resumed)
    ):
        return None
    try:
        config = AgentEgressProbeConfig.load(Path(path))
    except ValueError:
        get_bound_logger(run_id=context.run_id, team_id=context.team_id).warning(
            "agent_egress_observation_disabled",
            reason="invalid_configuration",
        )
        return None
    if config.team_id != context.team_id or str(config.run_id) != context.run_id:
        return None
    return path


def _check_github_api_resume(task_run: TaskRun) -> None:
    context = {"run_id": str(task_run.id)}
    try:
        supported = task_run.supports_github_api_resume()
    except GitHubApiResumeUnavailable as error:
        raise ProcessTaskTransientError(str(error), context, cause=error, capture=False) from error
    if not supported:
        raise TaskInvalidStateError(
            "Scoped GitHub API runs cannot be resumed into a successor",
            context,
            cause=RuntimeError("GitHub API resume is unsupported"),
        )


def _check_report_implementation_target(task: Task, repository: str | None, run_id: str) -> None:
    from products.signals.backend.facade.github_optional import (  # noqa: PLC0415
        RepositoryAccessTemporarilyUnavailable,
        pilot_repository_integration_id,
    )
    from products.signals.backend.facade.report_tasks import is_report_implementation_task  # noqa: PLC0415

    if not is_report_implementation_task(
        team_id=task.team_id, report_id=str(task.signal_report_source_id), task_id=str(task.id)
    ):
        return
    try:
        integration_id = pilot_repository_integration_id(task.team_id, repository) if repository else None
    except RepositoryAccessTemporarilyUnavailable as exc:
        if exc.wait is None:
            raise
        raise GitHubRateLimitedError(
            "GitHub throttled the implementation access check", {"run_id": run_id}, exc.wait
        ) from exc
    if integration_id is None:
        raise ProcessTaskFatalError(
            "The project no longer has GitHub access to the implementation repository.",
            {"run_id": run_id},
            cause=ValueError("GitHub repository unavailable"),
            capture=False,
            type="GitHubRepositoryUnavailable",
        )
    if task.github_integration_id != integration_id:
        updated = Task.objects.filter(
            pk=task.pk,
            team_id=task.team_id,
            created_by_id=task.created_by_id,
            repository=task.repository,
            github_integration_id=task.github_integration_id,
            deleted=False,
        ).update(github_integration_id=integration_id)
        if not updated:
            raise TaskRunNotReadyError("Implementation task changed during its GitHub access check", {"run_id": run_id})
        task.github_integration_id = integration_id


@activity.defn
@asyncify
@close_db_connections
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def get_task_processing_context(input: GetTaskProcessingContextInput) -> TaskProcessingContext:
    """Fetch task details and create the processing context for the workflow."""
    run_id = input.run_id
    posthoganalytics.tag("run_id", run_id)
    log_with_activity_context("Fetching task processing context", run_id=run_id)

    try:
        with StepTimer("load_task_run"):
            task_run = TaskRun.objects.select_related(
                "task__created_by",
                "task__team",
                "task__github_user_integration",
            ).get(id=run_id)
            posthoganalytics.tag("origin_product", task_run.task.origin_product)
            posthoganalytics.tag("run_environment", task_run.environment)
            posthoganalytics.tag("mode", (task_run.state or {}).get("mode", "background"))
    except ObjectDoesNotExist:
        # The row may simply not be visible yet (creating transaction not committed) or
        # be mid-cancel/delete. Retry rather than fail fatally so the transient window recovers.
        raise TaskRunNotReadyError(f"TaskRun {run_id} not found", {"run_id": run_id})

    log_with_activity_context("Fetching task details", run_id=run_id)

    task: Task = task_run.task
    if not task_run.matches_task_ownership(task):
        raise TaskInvalidStateError(
            f"TaskRun {run_id} belongs to a previous task owner",
            {"task_id": str(task.id), "run_id": run_id},
            cause=RuntimeError(f"TaskRun {run_id} ownership version is stale"),
        )
    if task.runtime == Task.Runtime.PI:
        ensure_task_run_session(task_run.id)

    team: Team = task.team
    organization_id = str(team.organization_id)
    if not task.created_by:
        raise TaskInvalidStateError(
            f"Task {task.id} has no created_by user",
            {"task_id": str(task.id), "run_id": run_id},
            cause=RuntimeError(f"Task {task.id} missing created_by field"),
        )

    assert task.created_by is not None

    state = task_run.state or {}
    if state.get("resume_from_run_id") or (task.runtime == Task.Runtime.PI and task_run.github_api_read_access is None):
        _check_github_api_resume(task_run)
    trial_origin = task.is_scout_experiment
    with StepTimer("resolve_actor"):
        actor_user = get_task_run_credential_user(task, state)
    if is_slack_interaction_state(state) and actor_user is None:
        raise TaskInvalidStateError(
            f"Task {task.id} has no valid Slack actor",
            {"task_id": str(task.id), "run_id": run_id},
            cause=RuntimeError(f"Task {task.id} missing Slack actor for task run {run_id}"),
        )
    distinct_id = (
        get_actor_distinct_id(actor_user) if actor_user else task.created_by.distinct_id or "process_task_workflow"
    )
    profile = task.stored_profile
    sandbox_environment_id = state.get("sandbox_environment_id")
    sandbox_environment_name: str | None = None
    allowed_domains: list[str] | None = None
    environment_custom_image_name: str | None = None
    has_explicit_custom_image = bool(state.get("custom_image_id"))

    if sandbox_environment_id:
        with StepTimer("load_sandbox_environment"):
            sandbox_environment = task_run.get_sandbox_environment()
        if sandbox_environment is None:
            raise TaskInvalidStateError(
                f"Sandbox environment {sandbox_environment_id} not accessible for team {task.team_id}",
                {"sandbox_environment_id": sandbox_environment_id, "team_id": task.team_id},
                cause=RuntimeError(
                    f"Sandbox environment {sandbox_environment_id} does not exist or is not accessible to the task creator"
                ),
            )
        else:
            sandbox_environment_name = sandbox_environment.name
            network_only = profile is not None and profile.network.picked_environment_network_only
            if network_only:
                # Imported here: workflow_tasks reaches this module back through the serializers.
                from products.tasks.backend.logic.services.workflow_tasks import (
                    WorkflowTaskSandboxEnvironmentInvalid,
                    validate_sandbox_environment,
                )

                # A queued run meets the rule a fresh trigger does, so editing the environment cannot widen it.
                try:
                    validate_sandbox_environment(task.team_id, sandbox_environment_id)
                except WorkflowTaskSandboxEnvironmentInvalid as error:
                    raise TaskInvalidStateError(
                        str(error),
                        {"sandbox_environment_id": sandbox_environment_id, "team_id": task.team_id},
                        cause=error,
                    )
            custom_image = None if network_only else sandbox_environment.custom_image
            if custom_image is not None:
                has_explicit_custom_image = True
                if not custom_image.is_accessible_to_user(task.created_by_id):
                    emit_agent_log(
                        run_id,
                        "warn",
                        f"Custom image '{custom_image.name}' is private to its creator; using the default base image",
                    )
                elif custom_image.has_usable_build:
                    environment_custom_image_name = custom_image.modal_image_name
                else:
                    emit_agent_log(
                        run_id,
                        "warn",
                        f"Custom image '{custom_image.name}' is not ready (status: {custom_image.status}); "
                        "using the default base image",
                    )
            if profile is not None and sandbox_environment.internal:
                allowed_domains = _profile_allowed_domains(profile.network)
            elif profile is not None and NetworkAccess.FULL not in profile.network.levels:
                raise TaskInvalidStateError(
                    f"Task profile {profile.key} does not accept sandbox environment {sandbox_environment_id}",
                    {"sandbox_environment_id": sandbox_environment_id, "profile": profile.key},
                    cause=RuntimeError(
                        f"Task profile {profile.key} limits network access, so its runs cannot use a picked environment"
                    ),
                )
            elif sandbox_environment.network_access_level == SandboxEnvironment.NetworkAccessLevel.FULL:
                allowed_domains = None
            else:
                allowed_domains = sandbox_environment.get_effective_domains()

            if allowed_domains is not None:
                log_with_activity_context(
                    f"Resolved sandbox environment '{sandbox_environment.name}' with agentsh allowlist: {format_allowed_domains_for_log(allowed_domains)}",
                    run_id=run_id,
                )
            else:
                log_with_activity_context(
                    f"Resolved sandbox environment '{sandbox_environment.name}' with full network access", run_id=run_id
                )
    elif profile is not None:
        allowed_domains = _profile_allowed_domains(profile.network)

    # A per-run image (picked at task start) wins over the environment's image.
    state_custom_image_id = state.get("custom_image_id")
    custom_image_fallback_reason: str | None = None
    if state_custom_image_id:
        with StepTimer("load_custom_image"):
            state_custom_image = SandboxCustomImage.get_accessible_for_task(
                image_id=state_custom_image_id, team_id=task.team_id, task_created_by_id=task.created_by_id
            )
        if state_custom_image is not None and state_custom_image.has_usable_build:
            environment_custom_image_name = state_custom_image.modal_image_name
        else:
            custom_image_fallback_reason = "unavailable" if state_custom_image is None else "not_ready"
            emit_agent_log(
                run_id,
                "warn",
                f"Requested custom image {state_custom_image_id} is missing, not accessible, or not ready; "
                "falling back to the environment or default base image",
            )

    repositories = state.get("repositories")
    run_repository = repositories[0] if isinstance(repositories, list) and repositories else task.repository
    if task.origin_product == Task.OriginProduct.SIGNAL_REPORT and task.signal_report_source_id:
        _check_report_implementation_target(task, run_repository, run_id)

    log_with_activity_context(
        "Task processing context created",
        task_id=str(task.id),
        run_id=run_id,
        team_id=task.team_id,
        repository=run_repository,
        origin_product=task.origin_product,
        environment=task_run.environment,
        distinct_id=distinct_id,
        sandbox_environment_id=sandbox_environment_id,
    )
    flags = _fetch_run_flags(distinct_id=distinct_id, organization_id=organization_id, run_id=run_id)
    # The PR follow-up loop reads GitHub checks and reviews, so it stays off for GitLab merge requests.
    pr_loop_enabled = task.repository_integration_id is None and task.origin_product == Task.OriginProduct.SIGNAL_REPORT
    log_with_activity_context(f"pr_loop_enabled: {pr_loop_enabled} for this task run", run_id=run_id)
    state_updates: dict[str, Any] = {PR_LOOP_ENABLED_STATE_KEY: pr_loop_enabled}
    include_live_context = state.get("include_live_context") is not False
    # The sandbox agent renders these into its skill roots at session start. Resolved here so the
    # sandbox needs no extra request on its boot path, and best-effort: a store failure must not
    # stop the run, it only leaves the sandbox without store skills for this session.
    store_skills_updates: dict[str, Any] | None
    try:
        if not include_live_context or state.get("disable_skills") is True:
            store_skills_updates = disabled_store_skills_state()
            state.update(store_skills_updates)
        else:
            with StepTimer("store_skills"):
                store_skills_updates = resolve_store_skills_state(team, actor_user or task.created_by, run_id=run_id)
    except Exception as e:
        log_with_activity_context("store_skills_resolve_failed", run_id=run_id, error=str(e))
        store_skills_updates = None
    if store_skills_updates is not None:
        state_updates.update(store_skills_updates)
    # The sandbox writes these as the agent's user-level AGENTS.md / CLAUDE.md at session start.
    # Best-effort for the same reason as store skills.
    state_remove_keys: list[str] = []
    try:
        with StepTimer("agent_instructions"):
            instruction_updates, state_remove_keys = agent_instructions_state_update(
                task, actor_user, ai_stage=state.get("ai_stage"), run_state=state
            )
        state_updates.update(instruction_updates)
    except Exception as e:
        log_with_activity_context("agent_instructions_resolve_failed", run_id=run_id, error=str(e))
    try:
        with StepTimer("persist_task_context"):
            TaskRun.update_state_atomic(task_run.id, updates=state_updates, remove_keys=state_remove_keys)
    except Exception as e:
        log_with_activity_context("run_state_stamp_failed", run_id=run_id, error=str(e))

    try:
        model_access = resolve_model_access(state)
    except ValueError as error:
        raise ProcessTaskFatalError(str(error), {"run_id": run_id}, cause=error, capture=False) from error
    if model_access.adapter is not None:
        _ensure_subscription_allowed(
            adapter=model_access.adapter,
            task_runtime=task.runtime,
            distinct_id=_plan_owner_distinct_id(team, model_access.owner_id),
            organization_id=organization_id,
            run_id=run_id,
        )
    if model_access.adapter == "codex":
        _ensure_codex_account_connected(model_access.owner_id, run_id)
    claude_model_access = model_access.access_for("claude")
    codex_model_access = model_access.access_for("codex")
    sandbox_event_ingest_enabled = model_access.kind == "own-subscription" or _is_sandbox_event_ingest_enabled(
        run_id=run_id, state=state
    )
    log_with_activity_context(
        f"sandbox_event_ingest_enabled: {sandbox_event_ingest_enabled} for this task run", run_id=run_id
    )
    agent_otel_telemetry_enabled = not trial_origin and (
        settings.DEBUG or state.get(AGENT_OTEL_TELEMETRY_STATE_KEY) is not False
    )
    with StepTimer("flag_context_layer"):
        context_layer_enabled = (
            include_live_context
            and not trial_origin
            and context_layer_facade.is_context_layer_enabled(organization_id=organization_id, distinct_id=distinct_id)
        )

    shared_infrastructure_egress = profile is None or profile.network.shared_infrastructure
    if codex_model_access == "own-subscription" and allowed_domains is not None and shared_infrastructure_egress:
        allowed_domains = [
            *allowed_domains,
            *(domain for domain in CODEX_SUBSCRIPTION_EGRESS_DOMAINS if domain not in allowed_domains),
        ]
    effective_network_policy: EffectiveNetworkPolicy | None = None
    if allowed_domains is not None:
        try:
            with StepTimer("network_policy"):
                effective_network_policy = _compile_effective_network_policy(
                    allowed_domains, shared_infrastructure=shared_infrastructure_egress
                )
        except NetworkPolicyValidationError as error:
            log_with_activity_context(
                "sandbox_network_policy_invalid",
                run_id=run_id,
                sandbox_environment_id=sandbox_environment_id,
                invalid_domain_positions=[item.index + 1 for item in error.invalid_domains],
            )
            raise SandboxNetworkPolicyError(
                "This sandbox environment contains an invalid allowed domain. Update its network settings and run the task again.",
                {
                    "run_id": run_id,
                    "sandbox_environment_id": sandbox_environment_id,
                    "invalid_domain_positions": [item.index + 1 for item in error.invalid_domains],
                },
                cause=error,
            ) from error

    _require_template_compatible_with_custom_image(state, environment_custom_image_name, run_id=run_id)
    vm_sandbox_decision = _resolve_modal_vm_sandbox(
        flags=flags,
        run_id=run_id,
        origin_product=task.origin_product,
        custom_image_available=environment_custom_image_name is not None,
        state=state,
    )
    use_modal_vm_sandbox = vm_sandbox_decision.use_vm_sandbox
    log_with_activity_context(f"use_modal_vm_sandbox: {use_modal_vm_sandbox} for this task run", run_id=run_id)
    custom_image_name: str | None = None
    if environment_custom_image_name:
        if use_modal_vm_sandbox:
            custom_image_name = environment_custom_image_name
            log_with_activity_context(f"Using custom base image: {custom_image_name}", run_id=run_id)
        else:
            if state_custom_image_id and custom_image_fallback_reason is None:
                custom_image_fallback_reason = "runtime_not_enabled"
            emit_agent_log(
                run_id,
                "warn",
                "This environment's custom image requires the VM runtime, which is not enabled for this run; "
                "using the default base image",
            )
    elif vm_sandbox_decision.default_custom_image:
        # Org-level default from the flag payload, only ever set when the run resolved to
        # the VM runtime — provisioning falls back to the plain VM base automatically if
        # this image is missing or unloadable.
        custom_image_name = vm_sandbox_decision.default_custom_image
        log_with_activity_context(
            f"Using the organization's default custom base image: {custom_image_name}", run_id=run_id
        )
    if (
        input.launches_agent
        and input.resumed_sandbox_id is None
        and (custom_image_fallback_reason is not None or CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY in state)
    ):
        try:
            if custom_image_fallback_reason is None:
                state.pop(CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY)
                TaskRun.update_state_atomic(task_run.id, remove_keys=[CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY])
            else:
                state[CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY] = custom_image_fallback_reason
                TaskRun.update_state_atomic(
                    task_run.id, updates={CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY: custom_image_fallback_reason}
                )
        except Exception as e:
            log_with_activity_context("custom_image_fallback_reason_stamp_failed", run_id=run_id, error=str(e))
    burstable_sandbox_resources_enabled = _is_burstable_sandbox_resources_enabled(
        run_id=run_id,
        state=state,
    )
    log_with_activity_context(
        f"burstable_sandbox_resources_enabled: {burstable_sandbox_resources_enabled} for this task run", run_id=run_id
    )
    overlap_clone_boot_enabled = _is_overlap_clone_boot_enabled(
        flags=flags,
        run_id=run_id,
        state=state,
    )
    log_with_activity_context(
        f"overlap_clone_boot_enabled: {overlap_clone_boot_enabled} for this task run", run_id=run_id
    )
    desktop_workspace_warm_enabled = _is_desktop_workspace_warm_enabled(
        flags=flags,
        run_id=run_id,
    )
    log_with_activity_context(
        f"desktop_workspace_warm_enabled: {desktop_workspace_warm_enabled} for this task run", run_id=run_id
    )
    agent_shadow_enabled = input.launches_agent and _is_agent_shadow_enabled(flags=flags)
    rtk_enabled = _is_rtk_enabled(
        flags=flags,
        run_id=run_id,
        state=state,
    )
    benjamin_enabled = _is_benjamin_enabled(
        flags=flags,
        run_id=run_id,
        origin_product=task.origin_product,
        state=state,
    )
    log_with_activity_context(
        f"rtk_enabled: {rtk_enabled}, benjamin_enabled: {benjamin_enabled} for this task run", run_id=run_id
    )
    # The same test that mints the token's interactive-run marker: user-started signals runs get
    # a finite wall-clock ceiling because their inference is unbilled and the generic interactive
    # exemption would leave them bounded only by the inactivity timer.
    interactive_max_run_duration_seconds = None
    if (
        (state or {}).get("mode") == "interactive"
        and is_interactive_signals_run(task, state)
        and settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS > 0
    ):
        interactive_max_run_duration_seconds = settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS

    sandbox_backend_state = state
    resumed_backend = input.resumed_sandbox_backend
    if (
        resumed_backend not in ("modal", "hogland")
        and input.resumed_sandbox_id is not None
        and input.resumed_sandbox_id == state.get("sandbox_id")
    ):
        persisted_backend = state.get("sandbox_backend")
        resumed_backend = persisted_backend if persisted_backend in ("modal", "hogland") else "modal"
    if resumed_backend in ("modal", "hogland"):
        sandbox_backend_state = {**state, "sandbox_backend": resumed_backend}

    sandbox_backend = _resolve_sandbox_backend(
        flags=flags,
        run_id=run_id,
        state=sandbox_backend_state,
        task_runtime=task.runtime,
        # Only a real user/environment image is a hogland incapability. The org default
        # image (default_custom_image, applied when the user picked none) is not — hogland
        # serves its golden equivalent — so it must not gate the run onto Modal.
        has_user_custom_image=environment_custom_image_name is not None,
    )
    use_modal_network_allowlist = True
    if sandbox_backend == "hogland":
        # Hogland runs are plain golden-template runs, so the Modal VM-runtime,
        # network-allowlist, and org-default-image preferences don't apply. Force them off
        # so provisioning builds a plain hogland box on the golden (not a Modal VM_BASE
        # config with a default image) and skips the Modal provider-layer allowlist. Egress
        # stays enforced in-box by agentsh, which keys on the run's allowed_domains
        # independently of use_modal_network_allowlist.
        use_modal_vm_sandbox = False
        use_modal_network_allowlist = False
        custom_image_name = None
    log_with_activity_context(f"sandbox_backend: {sandbox_backend} for this task run", run_id=run_id)
    # Pluggable-memory golden: only meaningful on hogland, and org-scoped like the
    # backend flag itself. Fails closed to the fixed-size golden on any error.
    use_hogland_hotplug_golden = sandbox_backend == "hogland" and _flag_enabled(
        flags, HOGLAND_HOTPLUG_GOLDEN_FEATURE_FLAG
    )
    log_with_activity_context(
        f"use_hogland_hotplug_golden: {use_hogland_hotplug_golden} for this task run", run_id=run_id
    )

    dev_stack_preview_enabled = _is_dev_stack_preview_enabled(
        flags=flags,
        run_id=run_id,
        origin_product=task.origin_product,
        use_modal_vm_sandbox=use_modal_vm_sandbox,
        custom_image_name=custom_image_name,
        repository=run_repository,
    )
    log_with_activity_context(
        f"dev_stack_preview_enabled: {dev_stack_preview_enabled} for this task run", run_id=run_id
    )
    pr_authorship_mode = get_pr_authorship_mode(task, state)
    user_github_integration_id = None
    if not (is_slack_interaction_state(state) and pr_authorship_mode.value == "user"):
        user_github_integration_id = str(task.github_user_integration_id) if task.github_user_integration_id else None
    if user_github_integration_id is None and pr_authorship_mode.value == "user":
        user_github_integration = resolve_user_github_integration_for_task(
            task,
            actor_user=actor_user,
            allow_refresh=False,
        )
        if user_github_integration is not None:
            user_github_integration_id = str(user_github_integration.integration.id)

    context = TaskProcessingContext(
        task_id=str(task.id),
        run_id=run_id,
        github_api_read_access_requested=task_run.github_api_read_access is not None,
        startup_requested_at=task_run.startup_requested_at,
        team_id=task.team_id,
        team_uuid=str(task.team.uuid),
        organization_id=str(task.team.organization_id),
        # A GitLab task gets no GitHub credential, so the GitHub refresh loop never rewrites its remote.
        github_integration_id=task.github_integration_id if task.repository_integration_id is None else None,
        github_user_integration_id=user_github_integration_id if task.repository_integration_id is None else None,
        repository_integration_id=task.repository_integration_id,
        repository=run_repository,
        distinct_id=distinct_id,
        origin_product=task.origin_product,
        profile_key=profile.key if profile else None,
        profile_idle_minutes=profile.idle_minutes if profile else None,
        profile_max_wake_minutes=profile.max_wake_minutes if profile else None,
        resume_snapshot_ttl_days=profile.resume_snapshot_ttl_days if profile else DEFAULT_RESUME_SNAPSHOT_TTL_DAYS,
        task_runtime=task.runtime,
        environment=task_run.environment,
        task_created_by_id=task.created_by_id,
        create_pr=input.create_pr and (profile is None or profile.create_pr),
        pr_loop_enabled=pr_loop_enabled,
        pr_babysit_enabled=pr_loop_enabled,
        context_layer_enabled=context_layer_enabled,
        state=state,
        stream_generation=input.stream_generation
        or get_task_run_stream_generation(run_id, run_uses_dedicated_stream(state)),
        _branch=task_run.branch,
        sandbox_environment_name=sandbox_environment_name,
        allowed_domains=allowed_domains,
        modal_domain_allowlist=(
            list(effective_network_policy.modal_domains) if effective_network_policy is not None else None
        ),
        agentsh_domain_allowlist=(
            list(effective_network_policy.agentsh_domains) if effective_network_policy is not None else None
        ),
        shared_infrastructure_egress=shared_infrastructure_egress,
        network_policy_fingerprint=(
            effective_network_policy.fingerprint if effective_network_policy is not None else None
        ),
        json_schema=task.json_schema,
        ci_prompt=task.ci_prompt,
        # Hogland has no resume-snapshot support yet; every run cold-boots there.
        use_modal_resume_snapshots=sandbox_backend != "hogland",
        sandbox_event_ingest_enabled=sandbox_event_ingest_enabled,
        sandbox_rotation_enabled=True,
        agent_otel_telemetry_enabled=agent_otel_telemetry_enabled,
        use_modal_vm_sandbox=use_modal_vm_sandbox,
        use_modal_network_allowlist=use_modal_network_allowlist,
        burstable_sandbox_resources_enabled=burstable_sandbox_resources_enabled,
        use_hogland_hotplug_golden=use_hogland_hotplug_golden,
        overlap_clone_boot_enabled=overlap_clone_boot_enabled,
        desktop_workspace_warm_enabled=desktop_workspace_warm_enabled,
        baked_repo_clone_enabled=True,
        agent_shadow_enabled=agent_shadow_enabled,
        custom_image_name=custom_image_name,
        rtk_enabled=rtk_enabled,
        benjamin_enabled=benjamin_enabled,
        claude_model_access=claude_model_access,
        codex_model_access=codex_model_access,
        continue_as_new_enabled=True,
        continue_as_new_history_threshold=settings.TASKS_CONTINUE_AS_NEW_HISTORY_THRESHOLD,
        interactive_max_run_duration_seconds=interactive_max_run_duration_seconds,
        sandbox_backend=sandbox_backend,
        dev_stack_preview_enabled=dev_stack_preview_enabled,
        pi_acp_conversation_enabled=task.runtime == Task.Runtime.PI and _is_pi_acp_enabled(flags=flags),
        gateway_ai_product=resolve_sandbox_ai_product(
            task.origin_product,
            state.get("ai_stage"),
            internal=task.internal,
            billing_product=state.get("billing_product"),
            profile_billing_product=profile.billing_product if profile else None,
        ),
        # Memory belongs to the task's creator, so a run another person drives must not read or write it.
        persist_agent_memory_enabled=receives_agent_memory(task)
        and (actor_user is None or actor_user.id == task.created_by_id)
        and not state.get("agent_memory_locked")
        and _flag_enabled(flags, PERSIST_AGENT_MEMORY_FEATURE_FLAG),
    )
    if input.launches_agent:
        egress_context = context
        if vm_sandbox_decision.default_custom_image and not has_explicit_custom_image:
            egress_context = replace(context, custom_image_name=None)
        enrollment = _agent_egress_enrollment_config(egress_context, flags=flags, input=input)
        context.agent_egress_enrollment_enabled = enrollment is not None
        context.agent_egress_maintain_for_run = enrollment is not None and enrollment.maintain_for_run
        context.agent_egress_github_api_reads = (
            enrollment is not None and enrollment.route_github_api_reads and context.github_api_read_access_requested
        )
        git_selected = input.supports_agent_egress_git_reads and _agent_egress_git_enabled(
            egress_context, enrollment, resumed=input.resumed_sandbox_id is not None
        )
        if state.get("agent_egress_git_reads") and not git_selected:
            raise TaskRunEnrollmentUnavailableError(
                "This run requires Git egress enrollment", {"run_id": context.run_id}
            )
        if git_selected:
            TaskRun.update_state_atomic(context.run_id, updates={"agent_egress_git_reads": True})
            context.state = {**(context.state or {}), "agent_egress_git_reads": True}
            context.agent_egress_git_reads = True
            context.custom_image_name = egress_context.custom_image_name
            context.dev_stack_preview_enabled = False
            context.baked_repo_clone_enabled = False
            context.use_modal_resume_snapshots = False
            context.sandbox_rotation_enabled = False
            context.continue_as_new_enabled = False
        context.agent_egress_observation_config = (
            settings.AGENT_EGRESS_ENROLLMENT_CONFIG
            if context.agent_egress_enrollment_enabled
            else _agent_egress_observation_config(context, resumed=input.resumed_sandbox_id is not None)
        )
    return context
