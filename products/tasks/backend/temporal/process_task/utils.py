from __future__ import annotations

import re
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Optional, cast
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from pydantic import BaseModel

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.enums import LabeledStrEnum
from posthog.integrations import IntegrationManager
from posthog.llm.gateway_client import GatewayNotConfiguredError, ensure_scout_trial_capture_ready
from posthog.models.github_integration_base import (
    GitHubInstallationToken,
    GitHubIntegrationBase,
    GitHubIntegrationError,
)
from posthog.models.integration import GitHubIntegration
from posthog.models.user import User
from posthog.models.user_integration import (
    NEEDS_REAUTHORIZATION_Q,
    NoAccessibleRepositories,
    ReauthorizationRequired,
    UserGitHubIntegration,
    UserIntegration,
)
from posthog.temporal.oauth import TOKEN_EXPIRATION_SECONDS, PosthogMcpScopes, has_write_scopes

from products.mcp_store.backend.facade.api import resolve_installations_for_sandbox
from products.mcp_store.backend.facade.contracts import UnmountedInstallation, UnmountedInstallationReason
from products.tasks.backend import model_catalog
from products.tasks.backend.constants import (
    ALLOWED_DIRECTORY_RESUME_SNAPSHOT_MOUNT_PATHS,
    CODEX_INITIAL_PERMISSION_MODE_CHOICES,
    EVAL_INTERACTION_ORIGIN,
    INITIAL_PERMISSION_MODE_CHOICES,
    RESUME_SNAPSHOT_KIND,
    InitialPermissionMode,
    filter_user_sandbox_env_vars,
    is_same_run_resume_idle_state,
    is_same_run_resume_state,
)
from products.tasks.backend.exceptions import (
    CredentialUnavailableError,
    GatewayTokenUnavailableError,
    ProcessTaskError,
    ProcessTaskFatalError,
    ProcessTaskTransientError,
)
from products.tasks.backend.facade.agent_run_starts import AGENT_PARENT_TASK_ID_STATE_KEY
from products.tasks.backend.facade.gateway import mint_private_gateway_token, revoke_private_gateway_token
from products.tasks.backend.facade.profiles import (
    MAX_MCP_EXCLUDE_TOOLS,
    GithubAccess,
    TaskProfile,
    find_task_profile,
    profile_repositories,
)
from products.tasks.backend.feature_flags import is_mcp_exec_skills_enabled
from products.tasks.backend.logic.model_access import ModelAccess, resolve_model_access
from products.tasks.backend.logic.services.desktop_gateway_token import (
    POSTHOG_CODE_CREDITS_EXHAUSTED_DETAIL,
    PRODUCT_CREDIT_BUCKET,
    record_gateway_token_refusal,
)
from products.tasks.backend.logic.services.gateway_model_pin import (
    FREE_TIER_PIN_KEY,
    GATEWAY_PRODUCT_STATE_KEY,
    PRODUCT_ALLOWED_MODELS,
)
from products.tasks.backend.logic.services.gateway_usage import record_gateway_routing
from products.tasks.backend.logic.services.local_skills import ENV_DISABLE_BUNDLED_SKILLS, bundled_skills_disabled
from products.tasks.backend.logic.services.mcp_url import resolve_mcp_url as _resolve_mcp_url

# Re-exported so existing activity/workflow imports keep working after the move to
# logic/services (non-temporal callers import run_actor directly).
from products.tasks.backend.logic.services.run_actor import (
    get_actor_distinct_id as get_actor_distinct_id,
    get_task_run_actor_user as get_task_run_actor_user,
    get_task_run_credential_user as get_task_run_credential_user,
    is_slack_interaction_state as is_slack_interaction_state,
    loop_owner_eligible_for_credentials,
)
from products.tasks.backend.logic.services.sandbox import is_public_sandbox_repo
from products.tasks.backend.metrics import observe_mcp_exclude_tools_over_cap
from products.tasks.backend.redis import get_tasks_cache
from products.tasks.backend.temporal.process_task.ai_gateway_token import (
    AI_GATEWAY_TOKEN_MINTS,
    MINTABLE_PRODUCTS,
    POSTHOG_CODE_PRODUCT,
    is_slack_origin,
    mint_refusal,
    mint_scoped_token,
    posthog_code_allowed_models,
    posthog_code_limit_tier,
    resolve_sandbox_ai_product,
    sandbox_product_routed,
    token_cap_usd,
)

if TYPE_CHECKING:
    from posthog.models.user import User

    from products.slack_app.backend.models import SlackThreadTaskMapping
    from products.tasks.backend.models import MCPBuiltInAgentKey, Task, TaskRun
    from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
        TaskProcessingContext,
    )

logger = logging.getLogger(__name__)


class PrAuthorshipMode(StrEnum):
    USER = "user"
    BOT = "bot"


class GitHubCredentialSource(StrEnum):
    # Caller-supplied static token on the run request; owned by the caller, un-refreshable by us.
    CALLER_TOKEN = "caller_token"
    # Acting user's refreshable server-side UserIntegration.
    SERVER_INTEGRATION = "server_integration"


# The labels repeat the values because the published OpenAPI enum lists these exact pairs.
class RunSource(LabeledStrEnum):
    MANUAL = "manual", "manual"
    SIGNAL_REPORT = "signal_report", "signal_report"
    AGENT = "agent", "agent"


def mcp_scopes_for_run_source(run_source: RunSource | None) -> Literal["read_only", "full"]:
    return "full" if run_source in (None, RunSource.MANUAL, RunSource.SIGNAL_REPORT) else "read_only"


# Origins whose runs are meant to carry a human git identity; everything else is bot-authored.
USER_AUTHORABLE_ORIGIN_PRODUCTS: tuple[str, ...] = ("user_created", "slack", "posthog_ai")


def is_user_authorable(origin_product: str | None, profile: TaskProfile | None) -> bool:
    if profile is not None:
        return profile.user_authorable_prs
    return origin_product in USER_AUTHORABLE_ORIGIN_PRODUCTS


# The labels repeat the values because the published OpenAPI enum lists these exact pairs.
class RuntimeAdapter(LabeledStrEnum):
    CLAUDE = "claude", "claude"
    CODEX = "codex", "codex"


class LLMProvider(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"


class ReasoningEffort(StrEnum):
    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"
    ULTRACODE = "ultracode"


CONTEXT_WINDOW_CHOICES: tuple[str, ...] = ("200k", "1m")


RUNTIME_PROVIDER_BY_ADAPTER: dict[RuntimeAdapter, LLMProvider] = {
    RuntimeAdapter(adapter): LLMProvider(provider)
    for adapter, provider in model_catalog.PROVIDER_BY_RUNTIME_ADAPTER.items()
}


def get_models_for_runtime_adapter(runtime_adapter: RuntimeAdapter | str | None) -> tuple[str, ...]:
    """Return the canonical model identifiers the given runtime adapter exposes.

    Empty tuple if the adapter is unknown. Mirrors `get_supported_reasoning_efforts`
    in spirit — small pure helper that callers can rely on when composing
    runtime/model picker UIs at the consumer layer.
    """
    if runtime_adapter is None:
        return ()
    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    return model_catalog.models_for_runtime_adapter(adapter_value)


def runtime_adapter_serves_model(runtime_adapter: RuntimeAdapter | str | None, model: str | None) -> bool:
    """Whether the adapter drives the model, whichever spelling the caller sends.

    An allowlist wants this rather than membership of `get_models_for_runtime_adapter`,
    which holds canonical ids and so rejects the provider-qualified spelling the gateway
    also serves and every resolver here accepts.
    """
    if runtime_adapter is None:
        return False
    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    return model_catalog.serves_model(adapter_value, model)


# Applied at fire time when a run or loop leaves its model unset ("" / None): a blank
# model means "let PostHog pick", so defaults can improve without rewriting stored loops.
DEFAULT_MODEL_BY_RUNTIME_ADAPTER: dict[str, str] = dict(model_catalog.DEFAULT_MODEL_BY_RUNTIME_ADAPTER)


def get_default_model_for_runtime_adapter(runtime_adapter: RuntimeAdapter | str | None) -> str | None:
    if runtime_adapter is None:
        return None
    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    return DEFAULT_MODEL_BY_RUNTIME_ADAPTER.get(adapter_value)


def get_provider_for_runtime_adapter(
    runtime_adapter: RuntimeAdapter | str | None,
) -> LLMProvider | None:
    if runtime_adapter is None:
        return None

    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    try:
        return RUNTIME_PROVIDER_BY_ADAPTER[RuntimeAdapter(adapter_value)]
    except ValueError:
        return None


def clamp_initial_permission_mode(
    runtime_adapter: str | None,
    initial_permission_mode: str | None,
) -> str | None:
    """The permission mode this adapter can launch with.

    A mode the caller already chose is kept when this adapter's vocabulary offers it;
    one named in the other runtime's terms — the caller may not know which runtime the
    run resolves to — falls to the adapter's baseline (`auto` for Codex, so a headless
    run doesn't stall on a prompt; `default` for Claude) rather than failing the run
    downstream.
    """
    if runtime_adapter == RuntimeAdapter.CODEX.value:
        if initial_permission_mode in CODEX_INITIAL_PERMISSION_MODE_CHOICES:
            return initial_permission_mode
        return "auto"
    if (
        runtime_adapter == RuntimeAdapter.CLAUDE.value
        and initial_permission_mode is not None
        and initial_permission_mode not in INITIAL_PERMISSION_MODE_CHOICES
    ):
        return "default"
    return initial_permission_mode


def apply_runtime_adapter_run_state(
    state: dict,
    runtime_adapter: str | None,
    *,
    initial_permission_mode: str | None,
) -> str | None:
    """Write the run-state keys a runtime adapter implies, returning the permission mode
    to launch with.

    The agent server derives the provider from the adapter, and the mode is clamped to
    the adapter's vocabulary (see ``clamp_initial_permission_mode``). Shared so the
    explicitly-pinned and resolved-default paths can't drift on what an adapter implies.
    """
    if not runtime_adapter:
        return initial_permission_mode

    provider = get_provider_for_runtime_adapter(runtime_adapter)
    if provider is not None:
        state["provider"] = provider.value
    return clamp_initial_permission_mode(runtime_adapter, initial_permission_mode)


def get_supported_reasoning_efforts(
    runtime_adapter: RuntimeAdapter | str | None,
    model: str | None,
) -> tuple[ReasoningEffort, ...]:
    if runtime_adapter is None or model is None:
        return ()

    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    return tuple(ReasoningEffort(effort) for effort in model_catalog.reasoning_efforts_for(adapter_value, model))


def get_reasoning_effort_error(
    runtime_adapter: RuntimeAdapter | str | None,
    model: str | None,
    reasoning_effort: ReasoningEffort | str | None,
) -> str | None:
    if runtime_adapter is None or model is None or reasoning_effort is None:
        return None

    effort_value = reasoning_effort.value if isinstance(reasoning_effort, ReasoningEffort) else reasoning_effort
    supported_efforts = get_supported_reasoning_efforts(runtime_adapter, model)
    if any(supported_effort.value == effort_value for supported_effort in supported_efforts):
        return None

    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter
    supported_values = ", ".join(effort.value for effort in supported_efforts) or "none"
    return (
        f"Reasoning effort '{effort_value}' is not supported for runtime_adapter "
        f"'{adapter_value}' and model '{model}'. Supported values: {supported_values}."
    )


def get_runtime_adapter_for_model(model: str | None) -> RuntimeAdapter | None:
    """Which runtime adapter serves `model`, per this catalogue.

    The adapter is a property of the model rather than an independent choice, so
    deriving it is what lets callers reject a `(runtime_adapter, model)` pair that
    disagrees with itself. `None` when no adapter claims the model.
    """
    adapter = model_catalog.runtime_adapter_for_model(model)
    return RuntimeAdapter(adapter) if adapter else None


def validate_model_selection(
    runtime_adapter: RuntimeAdapter | str | None,
    model: str | None,
    reasoning_effort: ReasoningEffort | str | None,
) -> None:
    """Raise `ValidationError` unless these three may be used together.

    The one place a picker or a write path can ask "is this selection legal?", so a
    linked-dropdown UI and the API that persists its output can't disagree.

    A model this catalogue serves under a different runtime is rejected outright. A model
    no runtime claims is left alone — callers whose model list comes from elsewhere (the
    LLM gateway, say) own that allowlist, and rejecting anything unrecognised here would
    make every newly served model look invalid.
    """
    adapter_value = runtime_adapter.value if isinstance(runtime_adapter, RuntimeAdapter) else runtime_adapter

    if adapter_value is not None and adapter_value not in {adapter.value for adapter in RuntimeAdapter}:
        valid_adapters = ", ".join(sorted(adapter.value for adapter in RuntimeAdapter))
        raise ValidationError(f"Unknown runtime_adapter '{adapter_value}'. Valid values: {valid_adapters}.")

    owning_adapter = get_runtime_adapter_for_model(model)
    if adapter_value is not None and owning_adapter is not None and owning_adapter.value != adapter_value:
        raise ValidationError(
            f"Model '{model}' runs on runtime_adapter '{owning_adapter.value}', not '{adapter_value}'. "
            f"Models for '{adapter_value}': {', '.join(get_models_for_runtime_adapter(adapter_value))}."
        )

    effort_error = get_reasoning_effort_error(adapter_value, model, reasoning_effort)
    if effort_error:
        raise ValidationError(effort_error)


def normalize_directory_resume_snapshot_mount_path(snapshot_mount_path: object) -> str | None:
    """Resolve where a directory resume snapshot may be mounted; ``None`` means "don't use it".

    A snapshot's content layout matches the path it was captured from, so a stored path outside
    the allowlist (notably the legacy "/tmp" default, whose mount replaced the live system temp
    dir and killed the sandbox) cannot be remapped to a safe path. A snapshot with no stored path
    predates the path stamp and cannot be restored either, so the resume falls back to a fresh
    sandbox.
    """
    if isinstance(snapshot_mount_path, str) and snapshot_mount_path in ALLOWED_DIRECTORY_RESUME_SNAPSHOT_MOUNT_PATHS:
        return snapshot_mount_path

    if snapshot_mount_path:
        logger.warning(
            "Directory resume snapshot has an unsupported mount path; invalidating the snapshot",
            extra={"snapshot_mount_path": snapshot_mount_path},
        )
    return None


def is_resume_snapshot_usable(mount_path: str | None, *, expires_at: str | None, now: datetime) -> bool:
    if mount_path is None:
        return False
    return expires_at is None or now < datetime.fromisoformat(expires_at)


class RunState(BaseModel, extra="allow"):
    pr_authorship_mode: PrAuthorshipMode | None = None
    auto_publish: bool | None = None
    github_credential_source: GitHubCredentialSource | None = None
    pr_base_branch: str | None = None
    run_source: RunSource | None = None
    signal_report_id: str | None = None
    runtime_adapter: RuntimeAdapter | None = None
    provider: LLMProvider | None = None
    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    context_window: str | None = None
    fast_mode: bool | None = None
    claude_model_access: Literal["posthog-gateway", "own-subscription"] | None = None
    codex_model_access: Literal["posthog-gateway", "own-subscription"] | None = None
    resume_from_run_id: str | None = None
    resume_from_import_run: bool = False
    same_run_resume: bool = False
    same_run_resume_idle: bool = False
    snapshot_external_id: str | None = None
    snapshot_mount_path: str | None = None
    snapshot_expires_at: str | None = None
    sandbox_id: str | None = None
    sandbox_url: str | None = None
    sandbox_connect_token: str | None = None
    sandbox_environment_id: str | None = None
    pending_user_message: str | None = None
    pending_user_artifact_ids: list[str] | None = None
    pending_user_message_ts: str | None = None
    initial_permission_mode: InitialPermissionMode | None = None
    slack_thread_url: str | None = None
    interaction_origin: str | None = None
    slack_sent_relay_ids: list[str] | None = None
    sandbox_template: str | None = None
    agent_memory_locked: bool = False

    @property
    def model_access(self) -> ModelAccess:
        return resolve_model_access(self.model_dump())

    def resume_snapshot_mount_path(self) -> str | None:
        return normalize_directory_resume_snapshot_mount_path(self.snapshot_mount_path)

    def resume_snapshot_is_usable(self) -> bool:
        return is_resume_snapshot_usable(
            self.resume_snapshot_mount_path(), expires_at=self.snapshot_expires_at, now=timezone.now()
        )

    def resume_snapshot_carry_state(self) -> dict[str, Any]:
        """State keys a successor run must copy (always the full set, never the external ID
        alone) to resume from this run's snapshot; ``{}`` when there is no usable snapshot."""
        if not self.snapshot_external_id or not self.resume_snapshot_is_usable():
            return {}
        carried: dict[str, Any] = {
            "snapshot_external_id": self.snapshot_external_id,
            "snapshot_kind": RESUME_SNAPSHOT_KIND,
        }
        mount_path = self.resume_snapshot_mount_path()
        if mount_path is not None:
            carried["snapshot_mount_path"] = mount_path
        if self.snapshot_expires_at is not None:
            carried["snapshot_expires_at"] = self.snapshot_expires_at
        # The snapshot holds files written during another member's turns.
        if self.agent_memory_locked:
            carried["agent_memory_locked"] = True
        return carried


def parse_run_state(state: dict[str, Any] | None) -> RunState:
    normalized_state = dict(state or {})
    normalized_state["same_run_resume"] = is_same_run_resume_state(state)
    normalized_state["same_run_resume_idle"] = is_same_run_resume_idle_state(state)
    return RunState.model_validate(normalized_state)


# TTL for the per-run GitHub user token cache. Kept for backward-compat with callers
# (notably the PostHog Desktop CLI) that still pass ``github_user_token`` on the run request.
# The server-side identity flow should be preferred going forward.
GITHUB_USER_TOKEN_CACHE_TTL_SECONDS = 6 * 60 * 60

# Minimum interval between MCP token refreshes pushed to a live sandbox. The
# OAuth tokens themselves are valid for 6h; we only need to rotate periodically
# so a long-running sandbox doesn't accumulate stale credentials.
MCP_TOKEN_REFRESH_INTERVAL_SECONDS = TOKEN_EXPIRATION_SECONDS / 2  # 3 hours


def sandbox_identity_scope(run_id: str, state: dict[str, Any] | None) -> str:
    """Cache scope for the MCP-session mark, whose readers reach the agent server over HTTP
    and hold no sandbox handle to key on. The GitHub mark takes a sandbox id directly.

    Keyed on the sandbox id so a replacement sandbox (fresh provision,
    snapshot restore, workflow retry) starts unmarked — nothing ever needs
    clearing. Falls back to the run id when state has no sandbox id yet.
    """
    return (state or {}).get("sandbox_id") or run_id


def _sandbox_identity_cache_key(kind: str, scope: str) -> str:
    return f"tasks:sandbox-{kind}:{scope}"


def _mark_sandbox_identity(kind: str, scope: str, user_id: int) -> None:
    get_tasks_cache().set(_sandbox_identity_cache_key(kind, scope), user_id, timeout=MCP_TOKEN_REFRESH_INTERVAL_SECONDS)


def _get_sandbox_identity_user(kind: str, scope: str) -> int | None:
    return get_tasks_cache().get(_sandbox_identity_cache_key(kind, scope))


def mark_sandbox_mcp_session(scope: str, user_id: int) -> None:
    """Record whose OAuth token the sandbox's live MCP session holds.

    Self-expires after MCP_TOKEN_REFRESH_INTERVAL_SECONDS, so an absent
    entry always reads as "must refresh".
    """
    _mark_sandbox_identity("mcp-session", scope, user_id)


def get_sandbox_mcp_session_user(scope: str) -> int | None:
    """User id the sandbox's MCP session was last bound to within the
    freshness window, or None when unknown."""
    return _get_sandbox_identity_user("mcp-session", scope)


def mark_sandbox_github_identity(sandbox_id: str, user_id: int) -> None:
    """Record which actor the sandbox's in-place GitHub credentials reflect.

    The value is the actor whose token was applied, or who was logged out (no usable
    access) — either way the sandbox no longer carries a *different* actor's identity,
    which is what every other writer checks before applying a token of its own.

    Takes the sandbox's own id rather than a scope derived from run state: a reader that
    resolved the id from a snapshot taken before the sandbox existed would look under a key
    nobody writes and read every sandbox as unmarked.

    Self-expires after MCP_TOKEN_REFRESH_INTERVAL_SECONDS; an absent entry reads as
    "must re-establish", which is always safe because re-establishing re-applies or
    clears rather than trusting stale creds.
    """
    _mark_sandbox_identity("github-identity", sandbox_id, user_id)


def get_sandbox_github_identity_user(sandbox_id: str) -> int | None:
    """Actor id the sandbox's GitHub credentials were last bound to (or logged
    out for) within the freshness window, or None when unknown."""
    return _get_sandbox_identity_user("github-identity", sandbox_id)


@dataclass(frozen=True)
class McpServerConfig:
    """Configuration for a remote MCP server matching the ACP McpServer schema.

    Matches the CLI --mcpServers JSON format:
    - type: "http" (streamable HTTP) or "sse"
    - name: server identifier
    - url: server endpoint
    - headers: list of {name, value} pairs
    - description: one-line summary of what the server does (pi only; the agent server
      strips it before handing the list to claude or codex over ACP)
    """

    type: str
    name: str
    url: str
    headers: list[dict[str, str]] = field(default_factory=list)
    description: str | None = None

    def to_dict(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "type": self.type,
            "name": self.name,
            "url": self.url,
            "headers": self.headers,
        }
        if self.description:
            config["description"] = self.description
        return config


def get_sandbox_api_url() -> str:
    # Local Docker caveat: this URL reaches the sandbox inside MCP server configs, which
    # (unlike the env vars in _DOCKER_URL_ENV_KEYS) are never rewritten to
    # host.docker.internal. With the localhost default, a local sandbox can't dial the
    # MCP Store proxy, so the agent SDK silently drops every store connector.
    return settings.SANDBOX_API_URL or settings.SITE_URL


def loop_mcp_installation_allowlist(state: dict | None) -> list[str] | None:
    """The connector allowlist a loop run snapshotted at fire time, read back from ``TaskRun.state``.

    Returns ``None`` only when there is no snapshot at all (every non-loop task, or pre-snapshot
    state) so the caller keeps its current unfiltered behavior. Once a loop snapshot exists, a
    missing or malformed id list fails closed to an empty allowlist (mount nothing) — a loop that
    selected no connectors, or whose config omitted the key, must not fall back to mounting every
    connector the owner has. A workflow snapshot keys its connectors by gateway server
    (``mcp_gateway_server_ids``) and carries no installation ids, so it lands here too: the run
    mounts nothing through the member path, and its selection applies through
    ``Task.mcp_gateway_server_allowlist`` on the agent path."""
    config_snapshot = (state or {}).get("config_snapshot")
    if not isinstance(config_snapshot, dict):
        return None
    connectors = config_snapshot.get("connectors")
    ids = connectors.get("mcp_installation_ids") if isinstance(connectors, dict) else None
    return [str(i) for i in ids] if isinstance(ids, list) else []


@frozen
class UserMcpServerConfigs:
    configs: list[McpServerConfig]
    unmounted: tuple[UnmountedInstallation, ...] = ()


_UNMOUNTED_REASON_NOTICES: dict[UnmountedInstallationReason, str] = {
    "needs_reconnect": "reconnect it in the MCP Store",
    "teammate_needs_reconnect": "the teammate who shared it needs to reconnect it",
    "server_disabled": "a project admin turned this server off",
    "revoked": "a project admin turned this server off for you",
    "not_shared": "share it with this agent in the MCP Store",
    "owner_only": "only the person who connected it can use it",
    "owner_left": "the person who connected it no longer has access to this project",
}


def unmounted_mcp_installations_notice(unmounted: Sequence[UnmountedInstallation]) -> str | None:
    """The run-log warning for connections the user expects but the run left out.

    A connection the run's own selection excluded, or one the user's personal copy replaced,
    is the expected outcome, so it is not reported.
    """
    missing = [
        f"{installation.name} ({_UNMOUNTED_REASON_NOTICES[installation.reason]})"
        for installation in unmounted
        if installation.reason in _UNMOUNTED_REASON_NOTICES
    ]
    if not missing:
        return None
    noun = "connection was" if len(missing) == 1 else "connections were"
    return f"{len(missing)} MCP Store {noun} not added to this run: {', '.join(missing)}."


def unmounted_mcp_installations_log_fields(unmounted: Sequence[UnmountedInstallation]) -> list[dict[str, str]]:
    return [
        {"id": installation.id, "name": installation.name, "scope": installation.scope, "reason": installation.reason}
        for installation in unmounted
    ]


def include_personal_mcp_for_task(task: Task, state: dict[str, Any] | None) -> bool:
    """Whether a run may pull the task creator's *personal* MCP installations.

    Internal/autonomous runs (support reply, signals) must never pull a
    resolved member's personal creds. Agent-specific grant filtering happens
    in the MCP Store facade.
    User-initiated Code runs get shared + the creator's personal installs.
    A run that an agent started is autonomous whatever its task's profile says,
    because no person chose to start it.
    """
    if AGENT_PARENT_TASK_ID_STATE_KEY in (state or {}):
        return False
    profile = task.stored_profile
    if profile is not None:
        return profile.personal_mcp
    return not task.internal


def get_user_mcp_server_configs(
    token: str,
    team_id: int,
    user_id: int | None = None,
    *,
    include_personal: bool = True,
    interaction_origin: str | None = None,
    slack_reply_context: bool = False,
    allowed_installation_ids: list[str] | None = None,
    origin_product: str | None = None,
    task_agent_key: str | None = None,
    credential_owner_id: int | None = None,
    allowed_gateway_server_ids: list[str] | None = None,
    profile: TaskProfile | None = None,
) -> UserMcpServerConfigs:
    """Fetch MCP Store installations for sandbox use and return configs.

    Unmapped tasks include shared team installations. Built-in agent tasks only
    include the connections granted to that agent: those ``credential_owner_id``
    granted, plus any member's team-scoped grants. They never include a member's
    personal installations. An agent task whose persisted owner is missing still
    mounts the team-scoped grants, which is what keeps autonomous runs
    (support replies, creatorless scouts) working. A mapped origin
    without its persisted agent marker gets no Store installations. Built-in
    agent handling is gated per team on the ``mcp-gateway`` rollout flag; teams without it
    resolve mapped origins like unmapped tasks. For unmapped tasks,
    ``include_personal`` includes the user's personal installations when a
    ``user_id`` is provided.

    ``allowed_installation_ids`` restricts the member-path mounts to a snapshotted allowlist (a
    loop run's selected ``mcp_installation_ids``): ``None`` leaves the set unfiltered (current
    behavior for regular tasks), an empty list mounts nothing, and a populated list keeps only
    those installations. Without it, an unattended loop run would mount every shared team connector
    rather than only the ones its owner chose.

    ``allowed_gateway_server_ids`` is the built-in agent counterpart (a scout's or workflow
    step's selection, from ``Task.mcp_gateway_server_allowlist``): it narrows the agent's
    mounts to the listed gateway servers regardless of grant scope. ``None`` leaves them
    unfiltered; an empty list mounts nothing. The facade applies each allowlist on its own
    path, so an agent run is never filtered by installation ids it does not mount by.

    The `x-posthog-mcp-consumer` header is set on every config so the agent's
    identity propagates through the MCP Store proxy to whichever upstream MCP
    the user installed. Non-PostHog upstreams ignore the header.

    ``unmounted`` carries the installations the run reached but left out, with the reason.

    A task whose stored ``profile`` turns off ``mcp_store_servers`` gets no Store installations,
    and the profile's ``mcp_agent`` replaces the origin mapping.

    Returns no configs on errors (non-fatal).
    """
    if origin_product == "account_audit":
        return UserMcpServerConfigs(configs=[])
    if profile is not None and not profile.mcp_store_servers:
        return UserMcpServerConfigs(configs=[])

    resolution = resolve_installations_for_sandbox(
        team_id,
        user_id=user_id,
        include_personal=include_personal,
        task_origin=origin_product,
        task_agent_key=task_agent_key,
        has_profile=profile is not None,
        profile_agent_key=cast("MCPBuiltInAgentKey | None", profile.mcp_agent) if profile is not None else None,
        credential_owner_id=credential_owner_id,
        allowed_installation_ids=allowed_installation_ids,
        allowed_gateway_server_ids=allowed_gateway_server_ids,
    )
    api_base = get_sandbox_api_url().rstrip("/")
    consumer = _resolve_mcp_consumer(
        interaction_origin, slack_reply_context=slack_reply_context, origin_product=origin_product
    )

    configs: list[McpServerConfig] = []
    for installation in resolution.mounted:
        headers = [
            {"name": "Authorization", "value": f"Bearer {installation.proxy_token or token}"},
            {"name": "x-posthog-mcp-consumer", "value": consumer},
        ]
        configs.append(
            McpServerConfig(
                type="http",
                name=installation.name,
                url=f"{api_base}{installation.proxy_path}",
                headers=headers,
                description=installation.description or None,
            )
        )

    return UserMcpServerConfigs(configs=configs, unmounted=resolution.unmounted)


def build_imported_mcp_server_configs(
    imported_servers: Any,
    existing_names: Iterable[str],
) -> list[McpServerConfig]:
    """Sandbox configs for client-imported MCP servers (TaskRun.imported_mcp_servers).

    Entries whose name collides with an already-resolved server (the PostHog MCP
    or an MCP Store installation) are dropped — existing servers win. Malformed
    entries are skipped rather than failing the launch; the shape was validated
    at run creation, so this only guards against drift in stored data.
    """
    if not isinstance(imported_servers, list):
        return []
    # Case-insensitive dedup to match the serializer's validation (reserved names
    # and within-list duplicates are compared lowercased); existing servers win.
    taken = {n.lower() for n in existing_names}
    configs: list[McpServerConfig] = []
    for server in imported_servers:
        if not isinstance(server, dict):
            continue
        name = server.get("name")
        url = server.get("url")
        if not isinstance(name, str) or not name or not isinstance(url, str) or not url:
            continue
        name_lower = name.lower()
        if name_lower in taken:
            continue
        taken.add(name_lower)
        server_type = server.get("type")
        headers = [
            {"name": header["name"], "value": header["value"]}
            for header in server.get("headers") or []
            if isinstance(header, dict) and isinstance(header.get("name"), str) and isinstance(header.get("value"), str)
        ]
        configs.append(
            McpServerConfig(
                type=server_type if server_type in ("http", "sse") else "http",
                name=name,
                url=url,
                headers=headers,
            )
        )
    return configs


def get_relayed_mcp_server_names(task_run: TaskRun, existing_names: Iterable[str]) -> list[str]:
    """Names of desktop-only MCP servers relayed into the run (TaskRun.relayed_mcp_servers).

    Names whose entry collides with an already-resolved MCP config (the PostHog MCP, an MCP Store
    installation, or an imported server) are dropped — existing servers win. Malformed entries are
    skipped rather than failing the launch; the shape was validated at run creation, so this only
    guards against drift in stored data.

    Not adapter-gated (unlike imported servers): the relay endpoints are loopback HTTP servers in
    the sandbox that always accept the connection and return an HTTP response (a relayed result, or
    a 503 on a genuine mid-run desktop disconnect). Codex's reachability probe treats any HTTP
    response — including a 503 — as reachable and only prunes on a transport failure, so a relay
    endpoint never gets pruned from a codex session the way an unreachable remote URL would.
    """
    relayed_servers = task_run.relayed_mcp_servers
    if not isinstance(relayed_servers, list):
        return []
    # Case-insensitive dedup to match the serializer's validation (reserved names
    # and within-list duplicates are compared lowercased); existing servers win.
    taken = {n.lower() for n in existing_names}
    names: list[str] = []
    for server in relayed_servers:
        if not isinstance(server, dict):
            continue
        name = server.get("name")
        if not isinstance(name, str) or not name:
            continue
        name_lower = name.lower()
        if name_lower in taken:
            continue
        taken.add(name_lower)
        names.append(name)
    return names


def get_imported_mcp_server_configs(task_run: TaskRun, existing_names: Iterable[str]) -> list[McpServerConfig]:
    """Sandbox configs for the run's client-imported MCP servers.

    Claude-only for now: codex-acp hard-fails the session when any configured
    MCP server is unreachable and the sandbox does no reachability pruning (an
    unset adapter defaults to claude). Used both at launch and when a mid-run
    refresh_session replaces the session's server list — the agent treats that
    list as authoritative, so leaving these out would drop them from the run.
    """
    runtime_adapter = (task_run.state or {}).get("runtime_adapter")
    if runtime_adapter not in (None, RuntimeAdapter.CLAUDE.value):
        return []
    return build_imported_mcp_server_configs(task_run.imported_mcp_servers, existing_names)


def _resolve_mcp_consumer(
    interaction_origin: str | None, *, slack_reply_context: bool = False, origin_product: str | None = None
) -> str:
    """Map the task's reply context to the `x-posthog-mcp-consumer` value.

    Slack reply contexts send `"slack"`, posthog_ai (Max) runs send `"posthog_ai"`,
    and eval harness runs send `"eval"`; everything else (the PostHog Desktop UI,
    API callers, missing origin) is treated as PostHog Desktop. Browser-created
    PostHog AI runs can lack an interaction origin, so their task origin selects
    the consumer that retains native widget data. Only `"posthog-code"` is a UI-apps host
    on the MCP server — it gates UI-apps payload emission, so `"posthog_ai"` and
    `"slack"` deliberately don't get UI apps. Keep the `"posthog-code"` literal
    in sync with `POSTHOG_CODE_CONSUMER` in
    `services/mcp/src/lib/client-detection.ts`.
    """
    if slack_reply_context or interaction_origin == "slack":
        return "slack"
    if interaction_origin == "posthog_ai" or (not interaction_origin and origin_product == "posthog_ai"):
        return "posthog_ai"
    if interaction_origin == EVAL_INTERACTION_ORIGIN:
        return EVAL_INTERACTION_ORIGIN
    return "posthog-code"


def mcp_exec_skills_env_vars(ctx: TaskProcessingContext) -> dict[str, str]:
    """Env that launches the sandbox without bundled product skills when this run gets them
    through the MCP `learn` command instead.

    Desktop runs keep their bundled skills: the MCP server excludes the `posthog-code`
    consumer from `learn`, so stripping them there would leave the agent with no skills.
    """
    if (ctx.state or {}).get("disable_skills") is True:
        return {ENV_DISABLE_BUNDLED_SKILLS: "1"}
    if _resolve_mcp_consumer(ctx.interaction_origin, origin_product=ctx.origin_product) == "posthog-code":
        return {}
    if not is_mcp_exec_skills_enabled(ctx.organization_id, ctx.distinct_id):
        return {}
    return {ENV_DISABLE_BUNDLED_SKILLS: "1"}


def posthog_code_keeps_bundled_skills(task_run: TaskRun) -> bool:
    """Whether a `posthog-code` run's agent can read the bundled `querying-posthog-data` skill.

    Mirrors what provisioning applies: `disable_skills` and the sandbox environment's
    `ENV_DISABLE_BUNDLED_SKILLS` strip the bundled skills, while the `learn` flag never strips
    them for this consumer. Pi runs are excluded because the pi agent does not load them.
    """
    if task_run.task.runtime == "pi" or (task_run.state or {}).get("disable_skills") is True:
        return False
    sandbox_environment = task_run.get_sandbox_environment()
    applied_variables, _ = filter_user_sandbox_env_vars(
        (sandbox_environment.environment_variables if sandbox_environment else None) or {}
    )
    return not bundled_skills_disabled(applied_variables)


# Names capabilities rather than describing the server, because the agent's tool search reads
# this before the PostHog MCP has ever connected.
POSTHOG_MCP_DESCRIPTION = (
    "Query and manage a PostHog project: events, insights, dashboards, SQL queries, "
    "feature flags, experiments, surveys, error tracking, session replay, logs, "
    "LLM analytics, and the data warehouse."
)

_MCP_EXCLUDE_TOOL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _unique_mcp_exclude_tools(names: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for name in names:
        token = name.strip().lower()
        if not _MCP_EXCLUDE_TOOL_NAME.fullmatch(token) or token in seen:
            continue
        seen.add(token)
        cleaned.append(token)
    return cleaned


def sanitize_mcp_exclude_tools(names: Sequence[str] | None) -> list[str]:
    if not names:
        return []
    return _unique_mcp_exclude_tools(names)[:MAX_MCP_EXCLUDE_TOOLS]


def _mcp_exclude_tool_names_in_state(state: dict[str, Any] | None) -> list[str]:
    raw = (state or {}).get("mcp_exclude_tools")
    if not isinstance(raw, list):
        return []
    return [name for name in raw if isinstance(name, str)]


def mcp_exclude_tools_from_state(state: dict[str, Any] | None) -> list[str]:
    return sanitize_mcp_exclude_tools(_mcp_exclude_tool_names_in_state(state))


def mcp_exclude_tools_for_task(task: Task, state: dict[str, Any] | None) -> list[str]:
    profile = task.stored_profile
    if profile is None:
        return mcp_exclude_tools_from_state(state)
    excluded = _unique_mcp_exclude_tools([*profile.mcp_exclude_tools, *_mcp_exclude_tool_names_in_state(state)])
    if len(excluded) > MAX_MCP_EXCLUDE_TOOLS:
        over_cap = excluded[MAX_MCP_EXCLUDE_TOOLS:]
        logger.warning(
            "task_mcp_exclude_tools_over_cap",
            extra={"task_id": str(task.id), "profile": profile.key, "over_cap_tools": over_cap},
        )
        observe_mcp_exclude_tools_over_cap(profile=profile.key)
        raise ProcessTaskFatalError(
            "The task hides more MCP tools than the sandbox can hide",
            {"task_id": str(task.id), "profile": profile.key, "excluded_tool_count": len(excluded)},
            cause=ValueError(f"{len(excluded)} hidden MCP tools exceed the limit of {MAX_MCP_EXCLUDE_TOOLS}"),
        )
    return excluded


def get_sandbox_ph_mcp_configs(
    token: str,
    project_id: int,
    *,
    scopes: PosthogMcpScopes = "read_only",
    interaction_origin: str | None = None,
    slack_reply_context: bool = False,
    task_id: str | None = None,
    origin_product: str | None = None,
    exclude_tools: Sequence[str] | None = None,
    bundled_skills: bool = False,
) -> list[McpServerConfig]:
    """Return PostHog MCP server configurations for sandbox agents.

    `task_id` is baked into an `X-PostHog-Task-Id` header so the MCP server (and through it the
    PostHog API) can deterministically attribute the agent's writes to its task — the LLM never
    handles its own task id.

    `origin_product` rides along as `X-PostHog-Task-Origin`. The consumer header can't carry it
    (scouts and Desktop tasks both send `posthog-code`), and the MCP server needs it to keep
    `exec` from advertising gateway tools to runs that mount those servers directly.

    `bundled_skills` sends `x-posthog-mcp-bundled-skills` for a `posthog-code` run whose agent has the
    bundled skills (see `posthog_code_keeps_bundled_skills`), so the MCP server can point
    `info execute-sql` at `querying-posthog-data` instead of inlining the full HogQL reference.

    Uses SANDBOX_MCP_URL if explicitly set, otherwise MCP_SERVER_URL. Returns an empty list when
    neither is set, because the instance has no MCP server.
    An explicit empty scope list also omits the server: internal-only tokens cannot initialize
    a PostHog MCP session.
    """
    if scopes == []:
        return []
    url = _resolve_mcp_url(sandbox_mcp_url=settings.SANDBOX_MCP_URL, mcp_server_url=settings.MCP_SERVER_URL)
    if not url:
        return []
    read_only = not has_write_scopes(scopes)
    consumer = _resolve_mcp_consumer(
        interaction_origin, slack_reply_context=slack_reply_context, origin_product=origin_product
    )
    headers = [
        {"name": "Authorization", "value": f"Bearer {token}"},
        {"name": "x-posthog-project-id", "value": str(project_id)},
        {"name": "x-posthog-mcp-version", "value": "2"},
        {"name": "x-posthog-read-only", "value": str(read_only).lower()},
        {"name": "x-posthog-mcp-consumer", "value": consumer},
    ]
    if bundled_skills and consumer == "posthog-code":
        headers.append({"name": "x-posthog-mcp-bundled-skills", "value": "true"})
    if task_id:
        headers.append({"name": "X-PostHog-Task-Id", "value": str(task_id)})
    if origin_product:
        headers.append({"name": "X-PostHog-Task-Origin", "value": origin_product})
    excluded = sanitize_mcp_exclude_tools(exclude_tools)
    if excluded:
        headers.append({"name": "x-posthog-exclude-tools", "value": ",".join(excluded)})
    return [
        McpServerConfig(
            type="http",
            name="posthog",
            url=url,
            headers=headers,
            description=POSTHOG_MCP_DESCRIPTION,
        )
    ]


# GitHub installation tokens expire after 1 hour and sandboxes refresh theirs every 20 minutes, so a
# token cached for 30 minutes still outlives the next refresh.
SCOPED_GITHUB_TOKEN_CACHE_TTL_SECONDS = 30 * 60
PUBLIC_GITHUB_REPOSITORY_CACHE_TTL_SECONDS = 5 * 60


def _private_repositories(repositories: Sequence[str]) -> list[str]:
    # Public sandbox repos clone without credentials and usually sit outside the installation,
    # where GitHub rejects a scoped mint that names them.
    return [repository for repository in repositories if not is_public_sandbox_repo(repository)]


def _installation_repository_names(github_integration: GitHubIntegrationBase, repositories: Sequence[str]) -> list[str]:
    # GitHub scopes a mint by bare repo name, so a repo another account owns would get the installation's
    # repo of the same name. Do not mint until the installation owner is known.
    owner = None if github_integration.account_name_needs_heal() else github_integration.organization().lower()
    if owner is None or any(repository.lower().rpartition("/")[0] != owner for repository in repositories):
        github_integration.ensure_account_name(force_refresh=True)
        if github_integration.account_name_needs_heal():
            return []
        owner = github_integration.organization().lower()
    names: set[str] = set()
    for repository in repositories:
        repository_owner, _, name = repository.lower().rpartition("/")
        if repository_owner == owner:
            names.add(name)
    return sorted(names)


def _sandbox_repositories(state: dict[str, Any] | None, repository: str | None) -> list[str]:
    # Same rule as TaskProcessingContext.github_access_repositories: what the run clones, plus any
    # repositories its creator granted on top. Never wider, so an empty grant keeps the clone scope.
    access = (state or {}).get("github_access_repositories")
    if isinstance(access, list) and access and all(isinstance(r, str) for r in access):
        return access
    pinned = (state or {}).get("repositories")
    if isinstance(pinned, list) and all(isinstance(r, str) for r in pinned):
        return pinned
    return [repository] if repository else []


def _resolve_installation_repository_names(
    github_integration: GitHubIntegrationBase, names: Sequence[str]
) -> list[str]:
    owner = github_integration.organization().lower()
    installed: dict[int, str] = {}
    for repository in github_integration.sync_repository_cache():
        repository_id = repository.get("id")
        full_name = repository.get("full_name")
        if isinstance(repository_id, int) and isinstance(full_name, str):
            repository_owner, _, name = full_name.lower().rpartition("/")
            if repository_owner == owner and name:
                installed[repository_id] = name

    installed_names = set(installed.values())
    resolved: set[str] = set()
    unavailable: list[str] = []
    for name in names:
        if name in installed_names:
            resolved.add(name)
            continue
        full_name = f"{owner}/{name}"
        response = github_integration.api_request("GET", f"/repos/{full_name}", endpoint="/repos/{owner}/{repo}")
        if response.status_code == 404:
            unavailable.append(full_name)
            continue
        if response.status_code != 200:
            raise GitHubIntegrationError("Failed to check GitHub repository access", status_code=response.status_code)
        repository = response.json()
        repository_id = repository.get("id")
        if isinstance(repository_id, int) and repository_id in installed:
            resolved.add(installed[repository_id])
        elif repository.get("private") is not False or repository.get("visibility") == "internal":
            unavailable.append(full_name)

    if unavailable:
        raise CredentialUnavailableError(
            f"Cannot access GitHub repositories: {', '.join(unavailable)}. "
            "Check that they exist and grant the GitHub App access in your installation settings, then retry.",
            {"repositories": unavailable},
        )
    return sorted(resolved)


def _scoped_token_cache_key(
    github_integration: GitHubIntegrationBase, names: Sequence[str], permissions: dict[str, str] | None = None
) -> str:
    key = f"task-sandbox-github-token:{github_integration.github_installation_id}:{','.join(names)}"
    if permissions:
        key += ":" + ",".join(f"{name}={level}" for name, level in sorted(permissions.items()))
    return key


def _readonly_token_cache_key(github_integration: GitHubIntegrationBase, names: Sequence[str]) -> str:
    return f"task-sandbox-github-readonly-token:{github_integration.github_installation_id}:{','.join(names)}"


def _cached_github_token(cache_key: str) -> str | None:
    try:
        cached = get_tasks_cache().get(cache_key)
    except Exception:
        logger.warning("Tasks cache read failed for %s", cache_key, exc_info=True)
        return None
    return cached if isinstance(cached, str) and cached else None


def _store_github_token(cache_key: str, token: str) -> None:
    try:
        get_tasks_cache().set(cache_key, token, timeout=SCOPED_GITHUB_TOKEN_CACHE_TTL_SECONDS)
    except Exception:
        logger.warning("Tasks cache write failed for %s", cache_key, exc_info=True)


def forget_cached_github_tokens(github_integration: GitHubIntegrationBase, repositories: Sequence[str]) -> None:
    names = _installation_repository_names(github_integration, _private_repositories(repositories))
    scoped_names = _installation_repository_names(github_integration, repositories)
    get_tasks_cache().delete_many(
        [
            _scoped_token_cache_key(github_integration, names),
            _readonly_token_cache_key(github_integration, names),
            *(
                _scoped_token_cache_key(github_integration, scoped_names, permissions)
                for permissions in SCOPED_SANDBOX_GITHUB_PERMISSIONS.values()
            ),
        ]
    )


def resolve_installation_github_integration(team_id: int, github_integration_id: int) -> GitHubIntegration | None:
    integration = IntegrationManager.github.oauth.get_many(team_id, [github_integration_id]).get(github_integration_id)
    if integration is None:
        return None
    return GitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)


def _mint_repository_scoped_token(
    github_integration: GitHubIntegrationBase,
    repositories: Sequence[str],
    permissions: dict[str, str] | None = None,
) -> str | None:
    names = _installation_repository_names(github_integration, repositories)
    if not names:
        return None
    cache_key = _scoped_token_cache_key(github_integration, names, permissions)
    cache = get_tasks_cache()
    cached = cache.get(cache_key)
    if isinstance(cached, str):
        return cached or None
    try:
        token = github_integration.mint_scoped_installation_token(permissions, repositories=names)
    except GitHubIntegrationError as error:
        if error.status_code != 422:
            raise
        resolved_names = _resolve_installation_repository_names(github_integration, names)
        if not resolved_names:
            cache.set(cache_key, "", timeout=PUBLIC_GITHUB_REPOSITORY_CACHE_TTL_SECONDS)
            return None
        token = github_integration.mint_scoped_installation_token(permissions, repositories=resolved_names)
    cache.set(cache_key, token, timeout=SCOPED_GITHUB_TOKEN_CACHE_TTL_SECONDS)
    return token


def _available_github_integration(team_id: int, github_integration_id: int) -> GitHubIntegration:
    integration = IntegrationManager.github.oauth.get(team_id, github_integration_id)
    github_integration = GitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)
    if github_integration.installation_unavailable():
        raise CredentialUnavailableError(
            "GitHub App installation for this integration is uninstalled or suspended",
            {"github_integration_id": github_integration_id},
        )
    return github_integration


def get_github_token(team_id: int, github_integration_id: int, repositories: Sequence[str] = ()) -> Optional[str]:
    github_integration = _available_github_integration(team_id, github_integration_id)
    private_repositories = _private_repositories(repositories)
    if private_repositories:
        return _mint_repository_scoped_token(github_integration, private_repositories)
    if github_integration.access_token_expired():
        github_integration.refresh_access_token()

    return github_integration.integration.access_token or None


# Downscope for sandboxes that only gather evidence (commit history, PR metadata) and must not be
# able to write anywhere. Every permission here must be one the PostHog GitHub App holds, or the
# mint 422s: contents/metadata back `gh api repos/.../commits`, pull_requests backs PR lookups.
READONLY_SANDBOX_GITHUB_PERMISSIONS: dict[str, str] = {
    "contents": "read",
    "metadata": "read",
    "pull_requests": "read",
}


def can_mint_readonly_github_token(team_id: int) -> bool:
    """Whether `get_readonly_github_token` has a team-level integration to mint from.

    Cheap preflight for callers that condition user-visible behavior (e.g. prompt guidance naming
    `gh`) on the token actually being obtainable — the flag alone can't tell a team that never
    connected GitHub from one that did. Same team-level-only rule as the mint itself; never raises.
    """
    try:
        return resolve_readonly_github_integration(team_id) is not None
    except Exception:
        logger.warning("Failed to resolve GitHub integration for team %d", team_id, exc_info=True)
        return False


def resolve_readonly_github_integration(team_id: int, *, include_unavailable: bool = False) -> GitHubIntegration | None:
    """The team-level integration a read-only mint may use, or None.

    Refuses the resolver's org-owner personal-integration fallback (its installation can span
    repos never connected to this team) and installations already marked permanently gone by a
    prior failed mint — re-minting those storms GitHub with doomed calls until the customer
    reconnects.
    """
    # Deferred to break a circular import — repo_selection.agent transitively imports the
    # process-task workflow, which imports this module.
    from products.tasks.backend.logic.repo_selection.agent import resolve_team_github_integration  # noqa: PLC0415

    integration = resolve_team_github_integration(team_id, team_only=True)
    if integration is None and include_unavailable:
        integration = resolve_team_github_integration(team_id, team_only=True, include_unavailable=True)
    if not isinstance(integration, GitHubIntegration) or (
        not include_unavailable and integration.installation_unavailable()
    ):
        return None
    return integration


def mint_readonly_github_credential(integration: GitHubIntegration, repository: str) -> GitHubInstallationToken | None:
    if not _private_repositories([repository]):
        return None
    names = _installation_repository_names(integration, [repository])
    if not names:
        return None
    try:
        return integration.mint_scoped_installation_credential(
            {"contents": "read", "metadata": "read"}, repositories=names
        )
    except GitHubIntegrationError as error:
        if error.status_code == 422:
            return None
        raise


def personal_repository_installation(
    user_id: int, repository: str, integration_id: UUID | None = None
) -> UserGitHubIntegration | None:
    from products.tasks.backend.temporal.process_task.sandbox_credentials import resolve_coordinated_user_token

    rows = UserIntegration.objects.filter(user_id=user_id, kind="github").exclude(NEEDS_REAUTHORIZATION_Q)
    if integration_id is not None:
        rows = rows.filter(pk=integration_id)
    for row in rows.order_by("pk"):
        github = UserGitHubIntegration(row, source="tasks_sandbox", priority=Priority.CRITICAL)
        if github.installation_unavailable() or not user_github_integration_is_usable(github):
            continue
        try:
            resolve_coordinated_user_token(github)
            if (
                not github.user_access_token_expired()
                and github.installation_can_access_repository(repository)
                and _installation_repository_names(github, [repository])
            ):
                return github
        except (ReauthorizationRequired, NoAccessibleRepositories, GitHubIntegrationError):
            continue
    return None


def personal_readonly_token(task: Task, repositories: Sequence[str]) -> str:
    if (
        task.github_user_integration_id
        and task.created_by_id
        and len(repositories) == 1
        and repositories[0] == task.repository
    ):
        github = personal_repository_installation(task.created_by_id, repositories[0], task.github_user_integration_id)
        if github:
            token = _mint_repository_scoped_token(github, repositories, READONLY_SANDBOX_GITHUB_PERMISSIONS)
            if token:
                return token
    raise CredentialUnavailableError("Reconnect GitHub to read the selected repository.", {"task_id": str(task.pk)})


LINKED_REPOSITORY_WRITE_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "metadata": "read",
    "pull_requests": "write",
}


def linked_repository_token(task: Task, cloned: Sequence[str]) -> str | None:
    """A token limited to the repositories the task's profile links, or None when the profile links none.

    It is minted from the creator's own GitHub installation, so it never reaches a repository the
    creator cannot. Linked repositories from other installations stay out of it: one token covers one
    installation, so the installation that holds most of them wins. An empty string means the profile
    limits the token and no repository is reachable.
    """
    linked = profile_repositories(task.profile, task.id)
    if linked is None:
        if task.profile and find_task_profile(task.profile) is None:
            return ""
        return None
    if task.github_access_limit == GithubAccess.NONE:
        return ""
    repositories = list(dict.fromkeys(name.lower() for name in [*linked, *cloned]))
    if not repositories or not task.created_by_id:
        return ""
    groups: dict[object, tuple[UserGitHubIntegration, list[str]]] = {}
    for repository in repositories:
        github = personal_repository_installation(task.created_by_id, repository)
        if github is not None:
            groups.setdefault(github.integration.pk, (github, []))[1].append(repository)
    if not groups:
        return ""
    github, names = max(groups.values(), key=lambda group: len(group[1]))
    permissions = (
        READONLY_SANDBOX_GITHUB_PERMISSIONS
        if task.github_access_limit == GithubAccess.READ
        else LINKED_REPOSITORY_WRITE_PERMISSIONS
    )
    return _mint_repository_scoped_token(github, names, permissions) or ""


def get_readonly_github_token(team_id: int, repositories: Sequence[str] = ()) -> Optional[str]:
    """Mint an ephemeral read-only GitHub token scoped to the sandbox repositories, or None.

    Resolves the same integration the repo-selection agent would use for this team, then mints an
    installation token downscoped to read-only permissions. Team-level installations only: the
    resolver's org-owner fallback returns a *personal* integration whose installation can span
    repositories never connected to this team, and an unpinned mint against it would read them
    all — a scheduled scout must never widen its reach beyond what the team itself connected.
    The scoped token is never persisted — the integration's cached token stays the
    full-permission credential other flows share. Returns None (never raises) when the team has
    no usable team-level integration or the mint fails: read access is an evidence-gathering
    nicety, and its absence must not fail the run.
    """
    try:
        integration = resolve_readonly_github_integration(team_id)
        if integration is None:
            logger.info("No mintable team-level GitHub integration for team %d, skipping read-only token", team_id)
            return None
        private_repositories = _private_repositories(repositories)
        names = _installation_repository_names(integration, private_repositories)
        if private_repositories and not names:
            return None
        cache_key = _readonly_token_cache_key(integration, names)
        cached = _cached_github_token(cache_key)
        if cached:
            return cached
        token = integration.mint_scoped_installation_token(
            READONLY_SANDBOX_GITHUB_PERMISSIONS, repositories=names or None
        )
        _store_github_token(cache_key, token)
        return token
    except Exception:
        logger.warning("Failed to mint read-only GitHub token for team %d", team_id, exc_info=True)
        return None


PUSH_SANDBOX_GITHUB_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "metadata": "read",
    "pull_requests": "read",
}


SCOPED_SANDBOX_GITHUB_PERMISSIONS: dict[str, dict[str, str]] = {
    "read": READONLY_SANDBOX_GITHUB_PERMISSIONS,
    "push": PUSH_SANDBOX_GITHUB_PERMISSIONS,
}


def get_scoped_github_token(
    team_id: int, github_integration_id: int, repositories: Sequence[str], permissions: dict[str, str]
) -> Optional[str]:
    return _mint_repository_scoped_token(
        _available_github_integration(team_id, github_integration_id), repositories, permissions
    )


def get_user_github_token(github_user_integration_id: str, repositories: Sequence[str] = ()) -> Optional[str]:
    """Return an installation token limited to repositories the linked GitHub user can open."""
    integration = UserIntegration.objects.get(id=github_user_integration_id)
    github_integration = UserGitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)
    private_repositories = _private_repositories(repositories)
    if not private_repositories:
        try:
            return github_integration.get_access_token()
        except NoAccessibleRepositories:
            return None
    resolved_repositories: list[str] = []
    for repository in private_repositories:
        resolved = github_integration.resolve_user_repository(repository)
        if resolved is None:
            return None
        resolved_repositories.append(resolved)
    return _mint_repository_scoped_token(github_integration, resolved_repositories)


def _normalize_repository(repository: str | None) -> str | None:
    if not repository:
        return None
    repository = repository.strip().lower()
    parts = repository.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return repository


def _repository_matches_cached_list(repositories: list[dict[str, Any]], repository: str) -> bool:
    return any(str(repo.get("full_name", "")).lower() == repository for repo in repositories)


def _user_integration_has_repository(
    integration: UserIntegration,
    repository: str | None,
    *,
    allow_refresh: bool,
) -> bool:
    if repository is None:
        return True

    github = UserGitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)
    cached_repositories = integration.repository_cache
    if isinstance(cached_repositories, list) and _repository_matches_cached_list(cached_repositories, repository):
        return True

    if not allow_refresh:
        return integration.repository_cache_updated_at is None

    repositories = github.list_all_cached_repositories()
    return _repository_matches_cached_list(repositories, repository)


def get_user_github_integration(
    user: User | None,
    *,
    github_user_integration_id: str | None = None,
    repository: str | None = None,
    allow_refresh: bool = False,
) -> UserGitHubIntegration | None:
    """Return a user's GitHub integration wrapper, optionally scoped to a repo."""
    if user is None:
        return None

    normalized_repository = _normalize_repository(repository)
    integrations = (
        UserIntegration.objects.filter(user=user, kind="github").exclude(NEEDS_REAUTHORIZATION_Q).order_by("created_at")
    )
    if github_user_integration_id:
        integrations = integrations.filter(id=github_user_integration_id)

    for integration in integrations:
        if _user_integration_has_repository(
            integration,
            normalized_repository,
            allow_refresh=allow_refresh,
        ):
            return UserGitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)

    return None


def resolve_user_github_integration_for_task(
    task: Task,
    *,
    actor_user: User | None = None,
    repository: str | None = None,
    allow_refresh: bool = False,
) -> UserGitHubIntegration | None:
    """Resolve the UserIntegration that should author a task's GitHub writes."""
    # A GitLab task never holds GitHub credentials, so code from its project cannot read them.
    if task.github_access_limit == GithubAccess.NONE or task.repository_integration_id is not None:
        return None
    user = actor_user or task.created_by
    if user is None:
        return None

    normalized_repository = _normalize_repository(repository or task.repository)
    selected_id = str(task.github_user_integration_id) if task.github_user_integration_id else None
    user_github_integration = get_user_github_integration(
        user,
        github_user_integration_id=selected_id,
        repository=normalized_repository,
        allow_refresh=allow_refresh,
    )
    if user_github_integration is not None:
        return user_github_integration

    team_integration = (
        IntegrationManager.github.oauth.get_many(task.team_id, [task.github_integration_id]).get(
            task.github_integration_id
        )
        if task.github_integration_id
        else None
    )
    team_installation_id = (
        str(team_integration.integration_id) if team_integration and team_integration.integration_id else None
    )
    if team_installation_id:
        integration = (
            UserIntegration.objects.filter(
                user=user,
                kind="github",
                integration_id=team_installation_id,
            )
            .exclude(NEEDS_REAUTHORIZATION_Q)
            .order_by("created_at")
            .first()
        )
        if integration is not None and _user_integration_has_repository(
            integration,
            normalized_repository,
            allow_refresh=allow_refresh,
        ):
            return UserGitHubIntegration(integration, source="tasks_sandbox", priority=Priority.CRITICAL)

    return get_user_github_integration(
        user,
        repository=normalized_repository,
        allow_refresh=allow_refresh,
    )


def user_github_integration_is_usable(user_github_integration: UserGitHubIntegration | None) -> bool:
    if user_github_integration is None:
        return False
    return (
        not user_github_integration.user_refresh_token_expired()
        and bool(user_github_integration.user_refresh_token)
        and bool(user_github_integration.user_access_token)
    )


def _github_user_token_cache_key(run_id: str) -> str:
    return f"task-run-github-user-token:{run_id}"


def cache_github_user_token(run_id: str, github_user_token: str) -> None:
    get_tasks_cache().set(
        _github_user_token_cache_key(run_id), github_user_token, timeout=GITHUB_USER_TOKEN_CACHE_TTL_SECONDS
    )


def get_cached_github_user_token(run_id: str) -> str | None:
    token = get_tasks_cache().get(_github_user_token_cache_key(run_id))
    return token if isinstance(token, str) and token else None


def get_github_credential_source(state: dict[str, Any] | None) -> GitHubCredentialSource | None:
    return parse_run_state(state).github_credential_source


def is_caller_token_run(run_id: str, state: dict[str, Any] | None) -> bool:
    """Whether a run is pinned to a caller-supplied static token (never the server integration).

    The durable run-state marker is authoritative and outlives the token cache. Runs created
    before the marker existed fall back to the legacy per-run cache while it is still populated.
    """
    source = get_github_credential_source(state)
    if source is not None:
        return source == GitHubCredentialSource.CALLER_TOKEN
    return get_cached_github_user_token(run_id) is not None


def get_sandbox_github_token(
    github_integration_id: int | None,
    *,
    run_id: str,
    state: dict[str, Any] | None = None,
    created_by: User | None = None,
    actor_user: User | None = None,
    task: Task | None = None,
    github_user_integration_id: str | None = None,
    repository: str | None = None,
    team_id: int | None = None,
) -> str | None:
    """Resolve a loop run's GitHub token, then re-check owner eligibility before handing it back.

    Resolving the token can make an external round-trip (user-integration refresh, installation
    token), so the eligibility lock in `_resolve_sandbox_github_token` can't be held across it. This
    outer gate re-verifies eligibility once resolution is done — the tightest safe boundary — so a
    deactivation or team-access revocation that commits during the round-trip still stops the token
    reaching the sandbox. Non-loop runs are unaffected."""
    token = _resolve_sandbox_github_token(
        github_integration_id,
        run_id=run_id,
        state=state,
        created_by=created_by,
        actor_user=actor_user,
        task=task,
        github_user_integration_id=github_user_integration_id,
        repository=repository,
        team_id=team_id,
    )
    loop_id = (state or {}).get("loop_id")
    if token is not None and loop_id is not None and task is not None:
        with transaction.atomic():
            if not loop_owner_eligible_for_credentials(task.created_by_id, task.team):
                logger.warning(
                    "loop_github_token_owner_ineligible_post_resolution",
                    extra={"run_id": run_id, "task_id": str(task.id)},
                )
                return None
    return token


def _installation_team_id(team_id: int | None, task: Task | None) -> int:
    if team_id is not None:
        return team_id
    if task is not None:
        return task.team_id
    raise ValueError("team_id or task is required to resolve the team GitHub integration")


def _resolve_sandbox_github_token(
    github_integration_id: int | None,
    *,
    run_id: str,
    state: dict[str, Any] | None = None,
    created_by: User | None = None,
    actor_user: User | None = None,
    task: Task | None = None,
    github_user_integration_id: str | None = None,
    repository: str | None = None,
    team_id: int | None = None,
) -> str | None:
    """Resolve the GitHub token used inside a task sandbox.

    Resolution order for ``USER`` authorship:

    1. Caller-supplied token cached at run-create time (backward compat for the
       PostHog Desktop CLI — wins when present so self-managed tokens still work).
    2. Server-side ``UserIntegration`` for the acting user, refreshing on demand.
    3. Team ``Integration`` token for legacy runs that predate persisted user identity.

    ``BOT`` authorship falls through to the team's ``Integration`` installation token.
    """
    pr_authorship_mode: PrAuthorshipMode | None
    if task is not None and task.github_access_limit == GithubAccess.NONE:
        return None
    if (
        task is not None
        and (linked := linked_repository_token(task, _sandbox_repositories(state, task.repository))) is not None
    ):
        return linked
    if task is not None and task.profile == "hogs_repository":
        return personal_readonly_token(task, _sandbox_repositories(state, task.repository))
    installation_team_id = _installation_team_id(team_id, task) if github_integration_id is not None else 0
    slack_interaction = is_slack_interaction_state(state)
    created_by = actor_user or created_by
    if task is not None:
        if actor_user is None and slack_interaction:
            actor_user = get_task_run_credential_user(task, state)
        created_by = actor_user or (task.created_by if not slack_interaction else None)
        repository = repository or task.repository
        github_user_integration_id = github_user_integration_id or (
            str(task.github_user_integration_id) if task.github_user_integration_id else None
        )
        pr_authorship_mode = get_pr_authorship_mode(task, state)
    else:
        run_state = parse_run_state(state)
        pr_authorship_mode = run_state.pr_authorship_mode
    repositories = _sandbox_repositories(state, repository)

    # Loop runs mint credentials as the owner, so gate every GitHub token resolution (initial
    # provisioning, snapshot resume, and refresh all reach here) on current owner eligibility. A
    # deactivated or team-access-revoked owner must not get a fresh team GitHub token handed to their
    # still-running loop while the async cancellation is in flight.
    loop_id = (state or {}).get("loop_id")
    if loop_id is not None and task is not None:
        owner_id = created_by.id if created_by is not None else task.created_by_id
        with transaction.atomic():
            if not loop_owner_eligible_for_credentials(owner_id, task.team):
                logger.warning("loop_github_token_owner_ineligible", extra={"run_id": run_id, "task_id": str(task.id)})
                return None

    scoped_permissions = SCOPED_SANDBOX_GITHUB_PERMISSIONS.get((state or {}).get("github_token_scope", ""))
    if scoped_permissions is not None:
        if github_integration_id is None:
            return None
        return get_scoped_github_token(installation_team_id, github_integration_id, repositories, scoped_permissions)

    if pr_authorship_mode == PrAuthorshipMode.USER:
        if task is not None and slack_interaction and created_by is None:
            raise ReauthorizationRequired(f"Slack run {run_id} requires an acting user with GitHub repo access.")
        cached = get_cached_github_user_token(run_id)
        if cached:
            return cached
        if get_github_credential_source(state) == GitHubCredentialSource.CALLER_TOKEN:
            # Caller-supplied token expired from cache and is un-refreshable by us. Do NOT
            # fall back to the creator's integration — that would silently swap identities.
            logger.warning(
                "Caller-supplied GitHub token unavailable; not substituting server integration",
                extra={"run_id": run_id},
            )
            return None
        if task is not None:
            user_github_integration = resolve_user_github_integration_for_task(
                task,
                actor_user=created_by,
                repository=repository,
                allow_refresh=True,
            )
        else:
            user_github_integration = get_user_github_integration(
                created_by,
                github_user_integration_id=github_user_integration_id,
                repository=repository,
                allow_refresh=True,
            )
        if user_github_integration is None:
            if github_integration_id is None or slack_interaction:
                raise ReauthorizationRequired(
                    f"User-authored run {run_id} requires a linked GitHub account with repo access."
                )
            return get_github_token(installation_team_id, github_integration_id, repositories=repositories)
        # Serialize the rotating mint per integration so concurrent runs (provisioning
        # clones and refresh loops) don't revoke each other's in-flight user token.
        from products.tasks.backend.temporal.process_task.sandbox_credentials import (  # noqa: PLC0415
            resolve_coordinated_user_token,
        )

        if github_integration_id is None:
            no_team_token: str | None = resolve_coordinated_user_token(user_github_integration)
            if no_team_token is None:
                raise ReauthorizationRequired(
                    f"User-authored run {run_id} requires a linked GitHub account with repo access."
                )
            return no_team_token
        try:
            token: str | None = resolve_coordinated_user_token(user_github_integration)
        except ReauthorizationRequired:
            if slack_interaction:
                raise
            token = None
        if token is not None:
            return token
        if slack_interaction:
            raise ReauthorizationRequired(
                f"User-authored run {run_id} requires a linked GitHub account with repo access."
            )
        return get_github_token(installation_team_id, github_integration_id, repositories=repositories)
    elif pr_authorship_mode == PrAuthorshipMode.BOT:
        if github_integration_id is not None:
            return get_github_token(installation_team_id, github_integration_id, repositories=repositories)
        # BOT fallback for teams without an Integration row: borrow the
        # installation access token from the UserIntegration the task was created with.
        if github_user_integration_id:
            return get_user_github_token(github_user_integration_id, repositories=repositories)
        return None
    # No authorship mode resolved (legacy callers without state and without a task).
    if github_integration_id is None:
        return None
    return get_github_token(installation_team_id, github_integration_id, repositories=repositories)


def format_allowed_domains_for_log(domains: list[str], limit: int = 5) -> str:
    if not domains:
        return "no custom domains"

    preview = ", ".join(domains[:limit])
    remaining = len(domains) - limit
    if remaining > 0:
        return f"{preview}, +{remaining} more"
    return preview


def get_sandbox_name_for_task(task_id: str) -> str:
    return f"task-sandbox-{task_id}"


def get_sandbox_otel_env_vars() -> dict[str, str]:
    """OTLP config for agent-server run telemetry (PostHog Logs/APM).

    Deliberately POSTHOG_-prefixed rather than the standard OTEL_* names: the
    sandbox env is inherited by user processes, and standard OTEL_* vars would
    make any OTel SDK in user code auto-export into our telemetry project.
    """
    if not (settings.SANDBOX_AGENT_OTEL_LOGS_URL and settings.SANDBOX_AGENT_OTEL_LOGS_TOKEN):
        return {}
    env_vars = {
        "POSTHOG_AGENT_OTEL_LOGS_URL": settings.SANDBOX_AGENT_OTEL_LOGS_URL,
        "POSTHOG_AGENT_OTEL_LOGS_TOKEN": settings.SANDBOX_AGENT_OTEL_LOGS_TOKEN,
    }
    if settings.SANDBOX_AGENT_OTEL_TRACES_URL:
        env_vars["POSTHOG_AGENT_OTEL_TRACES_URL"] = settings.SANDBOX_AGENT_OTEL_TRACES_URL
    return env_vars


def run_gateway_env_vars(ctx: TaskProcessingContext, task: Task) -> dict[str, str]:
    """The gateway routing/mint env for one run, derived from its server-side context.

    Every sandbox provisioning path calls this rather than spelling out the kwargs, so
    no path can silently drop the team, origin, stage, internal, or acting-identity
    context that scoped-token minting depends on. `ctx` is the run's
    TaskProcessingContext (duck-typed to avoid an import cycle); `task` the Task row.
    """
    from products.signals.backend.facade.trial import TrialExecutionRefused, start_task_trial

    trial = bool((ctx.state or {}).get("self_driving_funding", {}).get("funding") == "trial")
    if trial:
        if "own-subscription" in (ctx.claude_model_access, ctx.codex_model_access) or (
            ctx.task_runtime == "pi" and ctx.origin_product != "signals_scout"
        ):
            raise TrialExecutionRefused()
        start_task_trial(team=task.team, run_id=UUID(str(ctx.run_id)))
    if task.is_scout_experiment is True:
        ensure_scout_trial_capture_ready()
        if "own-subscription" in (ctx.claude_model_access, ctx.codex_model_access):
            raise GatewayNotConfiguredError("Scout trials require the AI gateway instead of subscription credentials")
        if ctx.task_runtime == "pi":
            raise GatewayNotConfiguredError("Scout trials require a runtime that supports the AI gateway")
        gateway_url = settings.SANDBOX_AI_GATEWAY_URL
        if not gateway_url:
            raise GatewayNotConfiguredError("Scout trials require SANDBOX_AI_GATEWAY_URL")
        token = mint_private_gateway_token(team_id=ctx.team_id, user=ctx.distinct_id, run_id=str(ctx.run_id))
        try:
            record_gateway_routing(run_id=ctx.run_id, team_id=ctx.team_id, uses_gateway=True)
        except Exception:
            revoke_private_gateway_token(token)
            raise
        return {
            "AI_GATEWAY_URL": gateway_url,
            "AI_GATEWAY_PRODUCTS": "signals_scout",
            "AI_GATEWAY_TOKEN": token,
            "AI_GATEWAY_TOKEN_CAP_USD": token_cap_usd(ctx.team_id, "signals_scout"),
            "AI_GATEWAY_PRODUCT": "signals_scout",
            "AI_GATEWAY_AI_STAGE": (ctx.state or {}).get("ai_stage") or "scout",
        }
    requires_pi_scout = (
        ctx.task_runtime == "pi"
        and ctx.origin_product == "signals_scout"
        and (ctx.state or {}).get("billing_product") != "posthog_ai"
    )
    if "own-subscription" in (ctx.claude_model_access, ctx.codex_model_access):
        if requires_pi_scout:
            raise GatewayNotConfiguredError("Pi scouts require the AI gateway")
        record_gateway_routing(run_id=ctx.run_id, team_id=ctx.team_id, uses_gateway=False)
        return {}
    ai_stage = (ctx.state or {}).get("ai_stage")
    profile = task.stored_profile
    profile_billing_product = profile.billing_product if profile else None
    ai_product = resolve_sandbox_ai_product(
        ctx.origin_product,
        ai_stage,
        internal=task.internal,
        billing_product=(ctx.state or {}).get("billing_product"),
        profile_billing_product=profile_billing_product,
    )
    try:
        env_vars = ai_gateway_env_vars(
            team_id=ctx.team_id,
            origin_product=ctx.origin_product,
            ai_stage=ai_stage,
            internal=task.internal,
            profile_billing_product=profile_billing_product,
            prior_slack_run=_task_has_stamped_slack_run(task, ctx.origin_product, ctx.state),
            distinct_id=ctx.distinct_id,
            state=ctx.state,
            model=ctx.model,
            runtime=ctx.task_runtime,
            run_id=str(ctx.run_id),
        )
        pinned = env_vars.pop(_PIN_KEY_ENV, None) or env_vars.get("AI_GATEWAY_PRODUCT")
        if not _record_pinned_gateway_product(ctx.run_id, ctx.state, pinned):
            if requires_pi_scout:
                raise ProcessTaskTransientError(
                    "Could not record the Pi scout's gateway model pin.",
                    {"team_id": ctx.team_id, "run_id": ctx.run_id},
                    RuntimeError("pin_unrecorded"),
                    capture=False,
                )
            raise gateway_token_unavailable("pin_unrecorded", ctx.team_id, ai_product)
    except ProcessTaskError:
        raise
    except Exception as e:
        if requires_pi_scout:
            raise ProcessTaskTransientError(
                "The Pi scout's AI gateway is temporarily unavailable.",
                {"team_id": ctx.team_id, "run_id": ctx.run_id},
                e,
                capture=False,
            ) from e
        raise gateway_token_unavailable("mint_failed", ctx.team_id, ai_product) from e
    if requires_pi_scout and not env_vars.get("AI_GATEWAY_TOKEN"):
        raise GatewayTokenUnavailableError(
            "Pi scouts require a scoped AI gateway token", {"team_id": ctx.team_id, "run_id": ctx.run_id}
        )
    if trial and not env_vars.get("AI_GATEWAY_TOKEN"):
        raise GatewayNotConfiguredError("Trial work requires accounted AI gateway execution")
    if not env_vars.get("AI_GATEWAY_TOKEN"):
        raise gateway_token_unavailable("mint_failed", ctx.team_id, ai_product)
    # Retry provisioning if coverage cannot be recorded.
    record_gateway_routing(run_id=ctx.run_id, team_id=ctx.team_id, uses_gateway=True)
    return env_vars


def _task_has_stamped_slack_run(task, origin_product: str | None, state: dict | None) -> bool:
    """Whether any run of this task carried the Slack stamp.

    A run started outside Slack gets fresh state, and the stamp is PATCH-protected, so a stamped run
    is server proof for the task.
    """
    from products.tasks.backend.models import TaskRun  # noqa: PLC0415

    if not is_slack_origin(origin_product) or is_slack_interaction_state(state):
        return False
    return TaskRun.objects.filter(task_id=task.id, state__interaction_origin="slack").exists()


# Carries a narrower pin than the product's own to the run stamp; popped before the env reaches the sandbox.
_PIN_KEY_ENV = "_AI_GATEWAY_PIN_KEY"


def _record_pinned_gateway_product(run_id: str, state: dict | None, minted_product: str | None) -> bool:
    """Stamp the run with the pinned product of its token. False leaves a pinned run unstamped."""
    from products.tasks.backend.models import TaskRun  # noqa: PLC0415

    pinned = minted_product if minted_product in PRODUCT_ALLOWED_MODELS else None
    if pinned == (state or {}).get(GATEWAY_PRODUCT_STATE_KEY):
        return True
    try:
        if pinned:
            TaskRun.update_state_atomic(run_id, updates={GATEWAY_PRODUCT_STATE_KEY: pinned})
        else:
            TaskRun.update_state_atomic(run_id, remove_keys=[GATEWAY_PRODUCT_STATE_KEY])
    except Exception:
        logger.warning("ai_gateway_token: failed to record the pinned product", extra={"run_id": run_id}, exc_info=True)
        return pinned is None
    return True


AI_CREDITS_EXHAUSTED_DETAIL = (
    "This project has used its monthly PostHog AI credits. "
    "Raise the AI credit limit in billing settings, or wait for the next billing period."
)


def ai_gateway_env_vars(
    *,
    team_id: int,
    origin_product: str | None = None,
    ai_stage: str | None = None,
    internal: bool = False,
    distinct_id: str | None = None,
    state: dict[str, Any] | None = None,
    model: str | None = None,
    runtime: str | None = None,
    prior_slack_run: bool = False,
    profile_billing_product: str | None = None,
    run_id: str | None = None,
) -> dict[str, str]:
    """Env vars routing listed products to the Go ai-gateway, shared by every
    injection site so the both-or-nothing guard cannot drift per site. Both
    settings or nothing: a URL with no product allowlist would route every
    sandbox caller, and a product list with no URL has nowhere to go.

    When the run's product is on the allowlist and a mint credential is
    configured, a per-run `phe_` scoped token is minted and injected as
    ``AI_GATEWAY_TOKEN``, with the product it is pinned to and the run's stage as
    ``AI_GATEWAY_PRODUCT`` / ``AI_GATEWAY_AI_STAGE``; the agent routes on those and
    treats its own task-run fetch as the fallback. The agent server routes to the
    Go gateway only when the token is present, so a run that cannot get one raises.
    """
    ai_product = resolve_sandbox_ai_product(
        origin_product,
        ai_stage,
        internal=internal,
        billing_product=(state or {}).get("billing_product"),
        profile_billing_product=profile_billing_product,
    )
    requires_pi_scout = (
        runtime == "pi" and origin_product == "signals_scout" and (state or {}).get("billing_product") != "posthog_ai"
    )
    if requires_pi_scout and not (
        ai_product == "signals_scout"
        and settings.SANDBOX_AI_GATEWAY_URL
        and settings.SANDBOX_AI_GATEWAY_MINT_KEY
        and settings.SANDBOX_AI_GATEWAY_PRODUCTS
        and sandbox_product_routed(ai_product, ai_stage, settings.SANDBOX_AI_GATEWAY_PRODUCTS)
    ):
        raise GatewayTokenUnavailableError(
            "Pi scouts require configured scoped AI gateway routing.", {"team_id": team_id}
        )
    if not (
        settings.SANDBOX_AI_GATEWAY_URL
        and settings.SANDBOX_AI_GATEWAY_PRODUCTS
        and settings.SANDBOX_AI_GATEWAY_MINT_KEY
    ):
        raise gateway_token_unavailable("not_configured", team_id, ai_product)
    if not (
        ai_product in MINTABLE_PRODUCTS
        and sandbox_product_routed(ai_product, ai_stage, settings.SANDBOX_AI_GATEWAY_PRODUCTS)
    ):
        raise gateway_token_unavailable("not_configured", team_id, ai_product)
    refusal = mint_refusal(
        ai_product,
        team_id=team_id,
        state=state,
        model=model,
        runtime=runtime,
        internal=internal,
        prior_slack_run=prior_slack_run,
        origin_product=origin_product,
    )
    if refusal:
        AI_GATEWAY_TOKEN_MINTS.labels(result="skipped").inc()
        # The deploy's log formatter drops `extra`, so the message carries the fields.
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure -- logs product, team id and a refusal code, no credential present
        logger.info(
            "ai_gateway_token: mint refused (ai_product=%s team_id=%s reason=%s)",
            ai_product,
            team_id,
            refusal,
            extra={"ai_product": ai_product, "team_id": team_id, "reason": refusal},
        )
        if requires_pi_scout:
            record_gateway_token_refusal("sandbox", refusal, ai_product=ai_product)
            raise GatewayTokenUnavailableError(
                "The AI gateway refused the Pi scout token.", {"team_id": team_id, "reason": refusal}
            )
        raise gateway_token_unavailable(refusal, team_id, ai_product)
    mint_kwargs: dict[str, Any] = {}
    if requires_pi_scout:
        mint_kwargs["raise_on_failure"] = True
    if ai_product == POSTHOG_CODE_PRODUCT:
        free_pin = posthog_code_allowed_models(team_id)
        if free_pin is not None:
            mint_kwargs["allowed_models"] = free_pin
        mint_kwargs["limit_tier"] = posthog_code_limit_tier(team_id, distinct_id)
    if run_id:
        mint_kwargs["run_id"] = run_id
    token = mint_scoped_token(ai_product=ai_product, team_id=team_id, user=distinct_id, **mint_kwargs)
    if not token:
        raise gateway_token_unavailable("mint_failed", team_id, ai_product)
    env_vars = {
        "AI_GATEWAY_URL": settings.SANDBOX_AI_GATEWAY_URL,
        "AI_GATEWAY_PRODUCTS": settings.SANDBOX_AI_GATEWAY_PRODUCTS,
        "AI_GATEWAY_TOKEN": token,
        "AI_GATEWAY_TOKEN_CAP_USD": token_cap_usd(team_id, ai_product),
        "AI_GATEWAY_PRODUCT": ai_product,
    }
    if "allowed_models" in mint_kwargs:
        env_vars[_PIN_KEY_ENV] = FREE_TIER_PIN_KEY
    if ai_stage:
        env_vars["AI_GATEWAY_AI_STAGE"] = ai_stage
    return env_vars


# Messages for reasons a retry won't change.
_REFUSAL_MESSAGES = {
    "ai_credits_exhausted": AI_CREDITS_EXHAUSTED_DETAIL,
    "org_deactivated": "This organization is deactivated.",
    "team_not_found": "This run's project no longer exists.",
}
_POSTHOG_CODE_REFUSAL_MESSAGES = {
    "model_outside_free_pin": "This run's model isn't included in the free plan. Choose a free-plan model or upgrade.",
    "model_outside_pin": "This run's model isn't available for PostHog Code cloud runs. Choose another model.",
    "posthog_code_credits_exhausted": POSTHOG_CODE_CREDITS_EXHAUSTED_DETAIL,
}
# A credit lookup or mint can succeed on the next attempt.
_TRANSIENT_REFUSALS = frozenset(
    {"mint_failed", "pin_unrecorded", *(f"{bucket}_unknown" for bucket in PRODUCT_CREDIT_BUCKET.values())}
)


def gateway_token_unavailable(reason: str, team_id: int, ai_product: str) -> ProcessTaskError:
    record_gateway_token_refusal("sandbox", reason, ai_product=ai_product)
    context: dict[str, Any] = {"team_id": team_id, "ai_product": ai_product, "reason": reason}
    if reason in _TRANSIENT_REFUSALS:
        # Also the run's final error after the last retry, so it can't promise one.
        return ProcessTaskTransientError(
            f"Couldn't get a PostHog AI token for this run (reason: {reason}). Try again in a few minutes.",
            context,
            RuntimeError(reason),
            capture=False,
        )
    if reason == "not_configured":
        logger.error("ai_gateway: %s run with no gateway configured (team_id=%s)", ai_product, team_id)
        return ProcessTaskFatalError(
            f"Cloud runs can't reach PostHog AI: the AI gateway isn't configured for {ai_product}.",
            context,
            RuntimeError(reason),
            capture=False,
        )
    messages = _POSTHOG_CODE_REFUSAL_MESSAGES if ai_product == POSTHOG_CODE_PRODUCT else {}
    message = messages.get(reason) or _REFUSAL_MESSAGES.get(reason, f"PostHog AI refused this run (reason: {reason}).")
    return GatewayTokenUnavailableError(message, context)


def get_pr_authorship_mode(task: Task, state: dict[str, Any] | None = None) -> PrAuthorshipMode:
    """Return the effective PR authorship mode for a run.

    Newer cloud runs store the mode in ``TaskRun.state``. Older user-created
    runs fall back to user authorship so they still get a human git identity.
    """
    from products.tasks.backend.models import Task as TaskModel

    run_state = parse_run_state(state)
    if run_state.run_source == RunSource.SIGNAL_REPORT:
        return PrAuthorshipMode.BOT
    if run_state.pr_authorship_mode is not None:
        return run_state.pr_authorship_mode

    profile = task.stored_profile
    if profile is not None:
        return PrAuthorshipMode(profile.default_pr_authorship)

    if task.origin_product in (TaskModel.OriginProduct.SIGNAL_REPORT, TaskModel.OriginProduct.POSTHOG_AI):
        return PrAuthorshipMode.BOT

    return PrAuthorshipMode.USER if task.origin_product in USER_AUTHORABLE_ORIGIN_PRODUCTS else PrAuthorshipMode.BOT


def is_bot_authorship_fallback(task: Task, run_id: str, state: dict[str, Any] | None = None) -> bool:
    """Whether this run was meant to carry a human git identity but couldn't.

    True exactly when the run's origin is user-authorable and it still resolved to bot
    authorship, which happens when the creator had no usable personal GitHub installation
    at creation time. Runs that are bot-authored by design (signal reports) and runs pinned
    to a caller-supplied token are excluded: neither would be fixed by anyone connecting
    their own GitHub.

    Selects the same population `upgrade_run_to_user_authorship` promotes, so a surface can
    tell someone their pull request went out under the bot's name and know that connecting
    is what changes it.
    """
    if not is_user_authorable(task.origin_product, task.stored_profile):
        return False
    if parse_run_state(state).run_source == RunSource.SIGNAL_REPORT:
        return False
    if get_pr_authorship_mode(task, state) != PrAuthorshipMode.BOT:
        return False
    return not is_caller_token_run(run_id, state)


def upgrade_run_to_user_authorship(
    task_run: TaskRun, actor_user: User | None, state: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Promote a run that fell back to bot authorship once its actor has a usable install.

    A run started by someone with no personal GitHub is created as `BOT` and that value is
    frozen in run state, so connecting GitHub mid-thread would otherwise never take effect —
    the agent asks for the connection precisely when it needs the code, and the next turn has
    to honor it. Only the fallback is promoted: a run that is bot-authored by design (signal
    reports) or pinned to a caller-supplied token keeps the identity it was given.

    There is no mirror image of this. A disconnection leaves the run on `USER` and lets token
    resolution fail, which logs the sandbox out; falling back to the team installation would
    hand broader access to someone who just revoked their own, and silently move PR authorship
    onto the bot.

    Returns the run's new persisted state when it was promoted, and None when nothing changed.
    The state passed in is left untouched.
    """
    from products.tasks.backend.models import TaskRun as TaskRunModel

    if actor_user is None:
        return None
    task = task_run.task
    if task.repository_integration_id is not None:
        return None
    if not is_user_authorable(task.origin_product, task.stored_profile):
        return None
    # Promotion is only for the creator. A thread participant's connection would retarget a run
    # they don't own, and later turns by a creator without one would then resolve to nothing
    # instead of the bot fallback they had. The cloud path refuses the same case outright.
    if task.created_by_id != actor_user.id:
        return None
    if get_pr_authorship_mode(task, state) != PrAuthorshipMode.BOT:
        return None
    if is_caller_token_run(str(task_run.id), state):
        return None

    # Nothing is pinned to the task: `Task.github_user_integration` only disambiguates *which*
    # install to use when a user has several, and token resolution finds this one on its own by
    # scoping to the repository. Writing it would put per-actor credential state on a row shared
    # by every run of the task, for no gain.
    if not user_github_integration_is_usable(
        resolve_user_github_integration_for_task(task, actor_user=actor_user, allow_refresh=False)
    ):
        return None

    promoted_state = TaskRunModel.update_state_atomic(
        task_run.id, updates={"pr_authorship_mode": PrAuthorshipMode.USER.value}
    )
    logger.info(
        "run_promoted_to_user_authorship",
        extra={"run_id": str(task_run.id), "task_id": str(task.id), "user_id": actor_user.id},
    )
    return promoted_state


def get_git_identity_env_vars(task: Task, state: dict[str, Any] | None = None) -> dict[str, str]:
    """Return git author/committer env vars for the sandbox.

    Runs with user authorship are attributed to the acting user.
    Bot-authored runs fall back to the Dockerfile defaults ("PostHog Desktop" /
    code@posthog.com).
    """
    if get_pr_authorship_mode(task, state) != PrAuthorshipMode.USER:
        return {}

    user = get_task_run_credential_user(task, state)
    if user is None:
        return {}

    name = user.get_full_name() or user.first_name or "PostHog User"
    email = user.email

    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def _message_record_key(kind: str, run_id: str, message_id: str) -> str:
    return f"tasks:followup-{kind}:{run_id}:{message_id}"


# Bounds how long after delivery a turn can finish and still get exact
# per-message attribution; longer turns fall back to the run-state actors.
DELIVERED_MESSAGE_TTL_SECONDS = 2 * 60 * 60


def record_delivered_message(
    run_id: str,
    message_id: str,
    *,
    actor_slack_user_id: str | None,
    person_message: str | None,
    person_message_ts: str | None = None,
) -> None:
    """Correlate a delivered message with its sender's Slack id and the sender's own words, so a
    relay echoing the message id can tag the exact speaker it answers and offer replies that fit
    what they asked. The sandbox only ever echoes an opaque id — resolution happens against values
    this server recorded itself, so a compromised sandbox cannot pick an arbitrary mention target."""
    records = {
        _message_record_key(kind, run_id, message_id): value
        for kind, value in (
            ("actor", actor_slack_user_id),
            ("person-message", person_message),
            ("person-message-ts", person_message_ts),
        )
        if value
    }
    if records:
        get_tasks_cache().set_many(records, timeout=DELIVERED_MESSAGE_TTL_SECONDS)


def _opening_record_key(run_id: str) -> str:
    return f"tasks:slack-opening-message:{run_id}"


def record_opening_slack_message(run_id: str, slack_thread_context: dict[str, Any] | None) -> None:
    """Keep the mention that opened a Slack run, so the relay that answers it can read what the person wrote.
    The opening turn has no delivered message id, so ``record_delivered_message`` cannot hold it."""
    if not slack_thread_context:
        return
    text = slack_thread_context.get("person_message")
    if not isinstance(text, str) or not text:
        return
    ts = slack_thread_context.get("user_message_ts")
    try:
        get_tasks_cache().set(
            _opening_record_key(run_id),
            {"text": text, "ts": ts if isinstance(ts, str) else None},
            timeout=DELIVERED_MESSAGE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("record_opening_slack_message_failed", extra={"run_id": run_id}, exc_info=True)


def take_opening_slack_message(run_id: str) -> tuple[str, str | None] | None:
    """The opening mention and its Slack ts, at most once per run, because only the first answer replies to it."""
    key = _opening_record_key(run_id)
    try:
        cache = get_tasks_cache()
        recorded = cache.get(key)
        if recorded is not None:
            cache.delete(key)
    except Exception:
        logger.warning("take_opening_slack_message_failed", extra={"run_id": run_id}, exc_info=True)
        return None
    if not isinstance(recorded, dict) or not isinstance(recorded.get("text"), str):
        return None
    ts = recorded.get("ts")
    return recorded["text"], ts if isinstance(ts, str) else None


def get_message_actor(run_id: str, message_id: str) -> str | None:
    return get_tasks_cache().get(_message_record_key("actor", run_id, message_id))


def is_explicit_slack_reply(task_run: TaskRun, message_id: str | None) -> bool:
    if message_id:
        return bool(get_message_actor(str(task_run.id), message_id))
    # The opening turn starts with the sandbox, before per-message sender records exist.
    state = task_run.state or {}
    return state.get("interaction_origin") == "slack" and bool(state.get("slack_actor_slack_user_id"))


def turn_person_message_ts(run_id: str | None, message_id: str | None) -> str | None:
    """The Slack ts of the message that started the turn answering ``message_id``, so a reaction can land on it."""
    if not (run_id and message_id):
        return None
    try:
        recorded = get_tasks_cache().get(_message_record_key("person-message-ts", run_id, message_id))
    except Exception:
        logger.warning(
            "turn_person_message_ts_lookup_failed", extra={"run_id": run_id, "message_id": message_id}, exc_info=True
        )
        return None
    return recorded if isinstance(recorded, str) and recorded else None


def turn_person_message(run_id: str | None, message_id: str | None, *, mention: str | None = None) -> str | None:
    """What the person said to start the turn that answers ``message_id``.

    ``mention`` is the message that opened the run, and only the run's first turn passes it: a later
    turn never falls back to it, because the mention is not what that turn answers.
    """
    if run_id and message_id:
        # The answer must still go out when the cache is down; the buttons then come from the answer alone.
        try:
            recorded = get_tasks_cache().get(_message_record_key("person-message", run_id, message_id))
        except Exception:
            logger.warning(
                "turn_person_message_lookup_failed",
                extra={"run_id": run_id, "message_id": message_id},
                exc_info=True,
            )
            recorded = None
        if isinstance(recorded, str) and recorded:
            return recorded
    return mention or None


def slack_reply_target(task_run: TaskRun, mapping: SlackThreadTaskMapping | None, message_id: str | None) -> str | None:
    """The recorded sender of the message a reply answers, else the run's actor, else the thread's actors."""
    state = task_run.state or {}
    return (
        (get_message_actor(str(task_run.id), message_id) if message_id else None)
        or state.get("slack_actor_slack_user_id")
        or (mapping.latest_actor_slack_user_id if mapping else None)
        or (mapping.mentioning_slack_user_id if mapping else None)
    )
