import json
import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Optional

from django.conf import settings

import temporalio
import temporalio.exceptions
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.workflow import ChildWorkflowCancellationType, ParentClosePolicy

from posthog.dataclasses import frozen
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.oauth import PosthogMcpScopes

from products.tasks.backend.constants import RESUME_SNAPSHOT_KIND, is_same_run_resume_state
from products.tasks.backend.error_telemetry import truncate_error_message
from products.tasks.backend.logic.services.sandbox import is_public_sandbox_repo
from products.tasks.backend.temporal.agent_egress import AgentEgressProbeWorkflow
from products.tasks.backend.temporal.babysit_pr.prompts import (
    MAX_RENDERED_COMMENTS,
    MAX_RENDERED_THREADS,
    build_wake_prompt,
)
from products.tasks.backend.temporal.babysit_pr.snapshot import AttentionSet, BabysitJournal, PRSnapshot
from products.tasks.backend.temporal.create_snapshot.workflow import CreateSnapshotForRepositoryInput
from products.tasks.backend.temporal.metrics import (
    increment_pr_babysit_decision,
    record_agent_boot_milestone_ms,
    sandbox_runtime_label,
)
from products.tasks.backend.temporal.patches import ci_follow_up_actionable_gate
from products.tasks.backend.temporal.process_task.activities.agent_egress import (
    AgentEgressProbeInput,
    await_agent_egress_git,
    await_agent_egress_github_api,
    await_agent_egress_github_api_helper,
)
from products.tasks.backend.temporal.process_task.activities.get_pr_babysit_snapshot import (
    GetPrBabysitSnapshotInput,
    get_pr_babysit_snapshot,
)
from products.tasks.backend.temporal.process_task.activities.get_pr_context import (
    GetPrContextInput,
    get_pr_context,
    is_pr_actionable,
)
from products.tasks.backend.temporal.process_task.activities.mark_pr_ready import MarkPrReadyInput, mark_pr_ready

from .activities.cleanup_sandbox import (
    CleanupSandboxInput,
    CompleteRunStreamInput,
    cleanup_sandbox,
    complete_run_stream,
)
from .activities.create_resume_snapshot import (
    CreateResumeSnapshotInput,
    CreateResumeSnapshotOutput,
    create_resume_snapshot,
)
from .activities.emit_progress_activity import EmitProgressInput, emit_progress_activity
from .activities.enforce_self_driving_quota import (
    SELF_DRIVING_QUOTA_CANCELLED,
    SELF_DRIVING_QUOTA_STOP_CHECKING,
    EnforceSelfDrivingRunQuotaInput,
    enforce_self_driving_run_quota,
)
from .activities.execute_task_in_sandbox import ExecuteTaskOutput
from .activities.feature_flags import (
    IsSlackAppAgentDesignEnabledForTaskActivityInput,
    is_slack_app_agent_design_enabled_for_task_activity,
)
from .activities.forward_pending_message import forward_pending_user_message
from .activities.get_sandbox_exit_reason import GetSandboxExitReasonInput, get_sandbox_exit_reason
from .activities.get_task_processing_context import (
    GetTaskProcessingContextInput,
    TaskProcessingContext,
    get_task_processing_context,
)
from .activities.materialize_context_layer import MaterializeContextLayerInput, materialize_context_layer_in_sandbox
from .activities.persist_agent_memory import MemoryEventIdentity, PersistAgentMemoryInput, persist_agent_memory
from .activities.post_slack_update import PostSlackUpdateInput, post_slack_update
from .activities.provision_sandbox import (
    GITHUB_TOKEN_RETRY_DELAYS_SECONDS,
    REPOSITORY_CLONE_RETRY_DELAYS_SECONDS,
    CheckoutBranchInSandboxInput,
    CloneRepositoryInSandboxInput,
    CloneRepositoryInSandboxOutput,
    CreateSandboxForRepositoryInput,
    CreateSandboxForRepositoryOutput,
    GetSandboxForRepositoryOutput,
    InjectFreshTokensOnResumeInput,
    InvalidateResumeSnapshotInput,
    PrepareSandboxForRepositoryInput,
    PrepareSandboxForRepositoryOutput,
    RestoreSandboxConnectionStateInput,
    checkout_branch_in_sandbox,
    clone_repository_in_sandbox,
    create_sandbox_for_repository,
    get_fresh_image_source_for_context,
    inject_fresh_tokens_on_resume,
    invalidate_resume_snapshot,
    prepare_sandbox_for_repository,
    restore_sandbox_connection_state,
)
from .activities.read_sandbox_logs import ReadSandboxLogsInput, read_sandbox_logs
from .activities.relay_sandbox_events import RelaySandboxEventsInput, relay_sandbox_events_deferred_completion
from .activities.run_wizard import RunWizardInput, run_wizard
from .activities.send_followup_to_sandbox import (
    SEND_FOLLOWUP_MAX_ATTEMPTS,
    STEER_DECLINED_OUTCOME,
    TURN_IN_FLIGHT_OUTCOME,
    SendFollowupToSandboxInput,
    send_followup_to_sandbox,
)
from .activities.slack_agent_design_signals import RelayAgentDesignSignalsInput, relay_agent_design_signals
from .activities.start_agent_server import (
    CollectAgentShadowResultInput,
    MarkRepoReadyInput,
    StartAgentServerInput,
    StartAgentServerOutput,
    await_agent_server_ready,
    collect_agent_shadow_result,
    launch_agent_server,
    mark_repo_ready,
    start_agent_server,
)
from .activities.start_dev_stack_preview import (
    StartDevStackPreviewInput,
    WaitDevStackPreviewInput,
    start_dev_stack_preview,
    wait_dev_stack_preview,
)
from .activities.switch_model_from_message import (
    CLASSIFY_BUDGET_SECONDS,
    SwitchModelFromMessageInput,
    switch_model_from_message,
)
from .activities.track_workflow_event import SANDBOX_DEADLINE_EVENT, TrackWorkflowEventInput, track_workflow_event
from .activities.update_task_run_status import (
    SANDBOX_GONE_STATE_KEY,
    TIMED_OUT_WALL_CLOCK_STATE_KEY,
    UpdateTaskRunStatusInput,
    complete_signal_spend,
    update_task_run_status,
)
from .credential_refresh import CredentialRefreshExitReason, run_credential_refresh_loop, sandbox_gone_error_message
from .slack_agent_design_relay import SlackAgentDesignRelayInput, SlackAgentDesignRelayWorkflow

DEAD_SANDBOX_ERROR_TYPES = ("SandboxNotRunningError", "SandboxNotFoundError")
RESUME_SNAPSHOT_INVALID_ERROR_TYPES = (*DEAD_SANDBOX_ERROR_TYPES, "ResumeSnapshotCredentialScrubError")
RUN_ENDING_FOLLOWUP_ERROR_TYPES = ("ActiveSessionCapError",)
MAX_ACCEPTED_MESSAGE_IDS = 500
# Keep in step with gitTransfersPerExecution in the egress proxy: a run that opens more
# Git transfers than this is refused with 429 rather than queued.
GIT_EGRESS_CLONE_CONCURRENCY = 4
_PATCH_ID_FAIL_RUN_ON_PRIMARY_CLONE_FAILURE = "tasks-fail-run-on-primary-clone-failure"
_PATCH_ID_GIT_EGRESS_CLONE_CONCURRENCY = "tasks-git-egress-clone-concurrency"
_PATCH_ID_SHARED_STARTUP_TIMING = "tasks-shared-startup-timing"
_PATCH_ID_BACKGROUND_SLACK_AND_TRACK = "tasks-background-slack-and-track"
_PATCH_ID_CHECKOUT_BRANCH_ON_UNRESTORED_RESUME = "tasks-checkout-branch-on-unrestored-resume"
_PATCH_ID_CREDENTIAL_REFRESH_READ_ACCESS = "tasks-credential-refresh-read-access"
_CREDENTIAL_REFRESH_READ_ACCESS_UNPATCHED_SINCE = datetime(2026, 12, 8, 13, 28, tzinfo=UTC)


class _TaskCompletedDuringSandboxCreation(Exception):
    pass


def _is_dead_sandbox_failure(error: BaseException) -> bool:
    cause = error.cause if isinstance(error, temporalio.exceptions.ActivityError) else error
    return (
        isinstance(cause, temporalio.exceptions.ApplicationError) and cause.type in RESUME_SNAPSHOT_INVALID_ERROR_TYPES
    )


def _failure_error_type(cause: BaseException | None, exc: Exception) -> str:
    cause_type = getattr(cause, "type", None)
    if isinstance(cause_type, temporalio.exceptions.TimeoutType):
        return cause_type.name.lower()
    if isinstance(cause_type, str) and cause_type:
        return cause_type
    return type(exc).__name__


def _message_dedupe_key(
    message_id: str,
    actor_user_id: int | None,
    message_context: dict[str, Any] | None,
) -> str:
    slack_user_id = (message_context or {}).get("actor_slack_user_id")
    actor_slack_user_id = slack_user_id if isinstance(slack_user_id, str) else ""
    return f"{actor_user_id or ''}:{actor_slack_user_id}:{message_id}"


@frozen
class ResumedSandboxState:
    """Loop state carried across continue_as_new to re-attach without re-provisioning."""

    sandbox_id: str
    sandbox_url: str
    connect_token: Optional[str]
    ci_repetitions: int
    jwt_kid: Optional[str] = None
    stream_generation: str | None = None
    pr_fingerprint: Optional[str]
    pr_progress_emitted: bool
    first_user_message_received: bool
    is_agent_design_enabled: bool
    last_active_time: Optional[str]  # ISO8601, or None if never active
    # Defaulted so continue_as_new payloads from pre-rollout runs deserialize.
    pr_unresolved_threads: int = 0
    ci_idle_skips: int = 0
    dev_stack_preview_enabled: bool = False
    babysit_journal: BabysitJournal = field(default_factory=BabysitJournal)
    ci_resume_snapshot_created: bool = False
    accepted_message_ids: list[str] = field(default_factory=list)
    # ISO8601 start of the whole continue_as_new chain, so the wall-clock cap is not
    # reset by a continuation. None on payloads written before this field existed.
    chain_started_at: Optional[str] = None
    agent_active: Optional[bool] = None
    end_of_turn_received: Optional[bool] = None
    last_turn_succeeded: bool = False
    last_agent_heartbeat_at: Optional[str] = None
    sandbox_ttl_expires_at: Optional[str] = None
    sandbox_ttl_snapshot_taken: bool = False
    sandbox_ttl_snapshot_saved: bool = False
    sandbox_rotation_idle: bool = False
    first_command_dispatched_recorded: bool = False
    first_agent_activity_recorded: bool = False
    boot_path: str | None = None
    image_source: str | None = None
    agent_ready_at: str | None = None
    agent_boot_interaction_telemetry_enabled: bool | None = None
    startup_worker_started_at: str | None = None
    startup_context_loaded_at: str | None = None
    sandbox_backend: str | None = None
    # The first execution's memory eligibility. A continuation reloads the context while a teammate
    # may be steering the run, which would switch persistence off for the creator's later turns.
    agent_memory_persist_enabled: bool | None = None
    agent_memory_last_actor_user_id: int | None = None
    agent_egress_maintain_for_run: bool = False


@frozen
class PreRotationSandbox:
    sandbox_id: str
    sandbox_url: str | None
    connect_token: str | None
    jwt_kid: str | None
    ttl_expires_at: datetime | None = None
    ttl_snapshot_taken: bool = False


@frozen
class SandboxRotation:
    """Outcome of a rotation attempt: the sandbox the run is now on, and the background
    tasks feeding it. ``sandbox_id`` is None when the run stayed where it was.

    ``routing_restored`` is False when a failed rotation could not point the run's persisted
    routing back at the sandbox still serving it, so follow-ups would address the replacement
    that was torn down.
    """

    sandbox_id: str | None = None
    relay_task: Optional["asyncio.Task[None]"] = None
    credential_refresh_task: Optional["asyncio.Task[None]"] = None
    routing_restored: bool = True
    snapshot_saved: bool = False
    reason: str = "none"


@dataclass(frozen=False)
class ProcessTaskInput:
    run_id: str
    create_pr: bool = True
    slack_thread_context: Optional[dict[str, Any]] = None
    posthog_mcp_scopes: PosthogMcpScopes = "read_only"
    prewarmed: bool = False
    initial_message: Optional["PendingFollowup"] = None
    # Set only on a continue_as_new continuation, to skip provisioning and re-attach.
    resumed_sandbox: Optional[ResumedSandboxState] = None
    stream_generation: str | None = None


@dataclass
class PendingFollowup:
    message: str | None
    artifact_ids: list[str]
    actor_user_id: int | None = None
    message_id: str | None = None
    # Signal context carried verbatim (e.g. actor_slack_user_id for reply
    # tagging); consumers validate the keys they read.
    context: dict[str, Any] = field(default_factory=dict)
    steer: bool = False
    sequence: int = 0


@dataclass
class ProcessTaskOutput:
    success: bool
    task_result: Optional[ExecuteTaskOutput] = None
    error: Optional[str] = None
    sandbox_id: Optional[str] = None


class TaskEvent(StrEnum):
    SIGNAL_RECEIVED = "signal_received"
    TIMEOUT_REACHED = "timeout_reached"
    MAX_DURATION_REACHED = "max_duration_reached"
    CI_FOLLOW_UP = "ci_follow_up"
    SANDBOX_GONE = "sandbox_gone"
    QUOTA_RECHECK = "quota_recheck"
    SANDBOX_TTL_APPROACHING = "sandbox_ttl_approaching"
    SANDBOX_TTL_REACHED = "sandbox_ttl_reached"


class CIFollowUpDecision(StrEnum):
    FIRE = "fire"
    SKIP = "skip"
    WAIT = "wait"
    NO_PR = "no_pr"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class _BabysitDispatch:
    snapshot: PRSnapshot
    attention: AttentionSet


# Legacy re-exports kept while process_task is still on the worker. New
# workers should import them directly from `products.tasks.backend.temporal.constants`.
from products.tasks.backend.temporal.constants import (  # noqa: E402
    CI_FOLLOW_UP_DELAY,
    DEFAULT_CI_MESSAGE,
    IN_FLIGHT_TURN_IDLE_TIMEOUT_SECONDS,
    INACTIVITY_TIMEOUT,
    MAX_CI_IDLE_SKIPS,
    MAX_CI_REPETITIONS,
    PENDING_MESSAGE_FORWARD_TIMEOUT_SECONDS,
    RELAY_SANDBOX_EVENTS_START_TO_CLOSE_TIMEOUT,
    SANDBOX_TTL_SNAPSHOT_LEAD,
    SEND_STEER_SIGNAL,
    STEERING_PROTOCOL_QUERY,
    STEERING_PROTOCOL_VERSION,
    WARM_IDLE_TIMEOUT,
)

_DEV_STACK_PREVIEW_WAIT_TIMEOUT = timedelta(minutes=15)

# How often a PR-less self-driving run re-checks the quota while waiting on agent activity. Frequent
# enough to catch a limit crossed by a parallel run's PR; each check is one Redis read.
SELF_DRIVING_QUOTA_RECHECK_INTERVAL = timedelta(minutes=5)

_ORIGIN_PRODUCT_SIGNAL_REPORT = "signal_report"

# Progress steps of sandbox setup. The Slack plan shows them until the first turn starts.
_SLACK_SETUP_PROGRESS_STEPS = frozenset({"sandbox", "clone", "checkout", "wizard", "agent"})

AGENT_LOST_ERROR_MESSAGE = "The agent stopped before finishing its turn"

_PATCH_ID_ROTATION_ACTIVITY_BEFORE_BOOT = "tasks-rotation-activity-before-boot"
_PATCH_ID_END_RUN_AT_SANDBOX_LIMIT = "tasks-end-run-at-sandbox-limit"


def _check_rotation_activity_before_boot() -> bool:
    if not workflow.in_workflow():
        return True
    return workflow.patched(_PATCH_ID_ROTATION_ACTIVITY_BEFORE_BOOT)


_PATCH_ID_PERSIST_AGENT_MEMORY = "persist-agent-memory-2026-11"
_PATCH_ID_SWITCH_MODEL_FROM_MESSAGE = "tasks-switch-model-from-message-2026-11"
# A synchronous activity keeps running after Temporal times it out, so the follow-up could reach the agent
# while the switch still changes its model. The timeout covers the classification budget, the model and
# effort commands (each bounded by agent_command.COMMAND_TIMEOUT_SECONDS, 15s), and the database work.
_SWITCH_MODEL_FROM_MESSAGE_TIMEOUT = timedelta(seconds=CLASSIFY_BUDGET_SECONDS + 2 * 15 + 15)


def _check_switch_model_from_message_patch() -> bool:
    # Outside a workflow no activity can run, so the switch is skipped rather than assumed.
    if not workflow.in_workflow():
        return False
    return workflow.patched(_PATCH_ID_SWITCH_MODEL_FROM_MESSAGE)


# Time left before sandbox expiry for the deadline snapshot, which a slow memory persist must not eat.
_ROTATION_SNAPSHOT_RESERVE = timedelta(minutes=5)
_PERSIST_AGENT_MEMORY_ATTEMPT_TIMEOUT = timedelta(minutes=3)


def _check_persist_agent_memory_patch() -> bool:
    if not workflow.in_workflow():
        return True
    return workflow.patched(_PATCH_ID_PERSIST_AGENT_MEMORY)


_PENDING_PROGRESS_FLUSH_SECONDS = 15.0

# `Task.OriginProduct.ONBOARDING`, mirrored as a literal so workflow code stays free of
# Django model imports.
_ONBOARDING_ORIGIN_PRODUCT = "onboarding"

# `Task.OriginProduct.WORKFLOW`, mirrored for the same reason.
_WORKFLOW_ORIGIN_PRODUCT = "workflow"


@temporalio.workflow.defn(name="process-task")
class ProcessTaskWorkflow(PostHogWorkflow):
    def __init__(self) -> None:
        self._context: Optional[TaskProcessingContext] = None
        self._stream_generation: str | None = None
        self._slack_thread_context: Optional[dict[str, Any]] = None
        self._opening_person_message: Optional[str] = None
        self._posthog_mcp_scopes: PosthogMcpScopes = "read_only"
        self._sandbox_id_for_cleanup: Optional[str] = None
        self._run_id_for_cleanup: str | None = None
        # Captured once the agent server is up, for handing to a continue_as_new continuation.
        self._sandbox_url: Optional[str] = None
        self._sandbox_connect_token: Optional[str] = None
        self._sandbox_jwt_kid: Optional[str] = None
        self._resume_snapshot_invalidated = False
        self._preview_progress_open: bool = False
        self._task_completed: bool = False
        self._completion_status: str = "completed"
        self._completion_error: Optional[str] = None
        self._completion_error_type: Optional[str] = None
        self._completion_failed_activity_type: Optional[str] = None
        self._completion_failed_activity_retry_state: Optional[str] = None
        # State marker recorded with the terminal status (e.g. sandbox_gone), so the
        # reason a run ended stays machine-readable without abusing error_message.
        self._completion_timeout_marker: Optional[str] = None
        self._heartbeat_received: bool = False
        self._client_activity_received: bool = False
        self._agent_active: Optional[bool] = None
        self._end_of_turn_received: Optional[bool] = None
        self._last_turn_succeeded = False
        self._turn_ended_received = False
        self._turn_completion_signal_count = 0
        self._last_agent_heartbeat_at: Optional[datetime] = None
        self._sandbox_rotation_idle = False
        self._sandbox_activity_count = 0
        self._prewarmed: bool = False
        self._first_user_message_received: bool = False
        self._sandbox_gone: bool = False
        self._sandbox_exit_reason: str | None = None
        self._sandbox_exit_reason_lookup_id: str | None = None
        self._pending_followup: PendingFollowup | None = None
        self._pending_followups: list[PendingFollowup] = []
        self._next_followup_sequence: int = 0
        self._accepted_message_ids: list[str] = []
        self._accepted_message_id_set: set[str] = set()
        self._active_followup_task: asyncio.Task[None] | None = None
        self._agent_egress_observation_task: asyncio.Task[None] | None = None
        self._git_egress_supported = False
        self._shutting_down: bool = False
        self._ci_repetitions: int = 0
        self._ci_idle_skips: int = 0
        self._last_active_time: Optional[datetime] = None
        # Start of the continue_as_new chain, carried across continuations so the
        # wall-clock cap measures the whole chain rather than restarting per run.
        # None on the first execution, where workflow.info().start_time is the anchor.
        self._chain_started_at: Optional[datetime] = None
        # Tracks which progress step is currently in-progress (step, label,
        # group) so we can emit a "failed" transition from the workflow-level
        # exception handler onto the right card.
        self._current_progress_step: Optional[tuple[str, str, str]] = None
        self._pr_fingerprint: Optional[str] = None
        # Last observed unresolved review-thread count. Starting at 0 means
        # feedback posted before the first poll still reads as new.
        self._pr_unresolved_threads: int = 0
        # Emit the "PR opened / keeping CI green" progress once, the first time we observe a PR — the
        # agent opens it mid-run and then keeps it green, so without this the UI dead-ends at "Started agent".
        self._pr_progress_emitted: bool = False
        self._babysit_journal: BabysitJournal = BabysitJournal()
        self._pending_babysit: Optional[_BabysitDispatch] = None
        self._ci_resume_snapshot_created: bool = False
        self._sandbox_ttl_expires_at: Optional[datetime] = None
        self._sandbox_ttl_snapshot_taken: bool = False
        self._sandbox_ttl_snapshot_saved: bool = False
        # Decided once at workflow start; gates the placeholder skip + relay spawn.
        self._is_agent_design_enabled: bool = False
        self._dev_stack_preview_enabled: bool = False
        # Deadline-based so heartbeats waking the event loop don't keep resetting the timer.
        self._self_driving_quota_next_check_at: Optional[datetime] = None
        self._self_driving_quota_checks_active: bool = True
        self._current_slack_relay_workflow_id: Optional[str] = None
        # A relay started during provisioning that the first turn_started must reuse.
        self._early_slack_relay_open: bool = False
        self._agent_shadow_launched = False
        self._first_command_dispatched_recorded = False
        self._first_agent_activity_recorded = False
        self._boot_path: str | None = None
        self._image_source: str | None = None
        self._agent_ready_at: datetime | None = None
        self._startup_worker_started_at: datetime | None = None
        self._startup_context_loaded_at: datetime | None = None
        # Milestones the agent hits before readiness is stamped, sampled once it is.
        self._boot_milestones_before_ready: list[tuple[str, datetime]] = []
        self._boot_telemetry_tasks: list[asyncio.Task[None]] = []
        self._progress_chain: asyncio.Task[None] | None = None
        self._slack_setup_chain: asyncio.Task[None] | None = None
        self._pending_progress_activities: dict[asyncio.Task[None], str] = {}
        self._agent_boot_interaction_telemetry_enabled = False
        self._agent_memory_persist_enabled = False
        self._agent_memory_persist_task: asyncio.Task[None] | None = None
        self._agent_memory_persisted_turns = 0
        self._agent_memory_sandbox_id: str | None = None
        self._agent_memory_persist_closed = False
        self._agent_memory_last_actor_user_id: int | None = None

    @property
    def context(self) -> TaskProcessingContext:
        if self._context is None:
            raise RuntimeError("context accessed before being set")
        return self._context

    @staticmethod
    def _should_skip_followup(message: str | None, artifact_ids: list[str]) -> bool:
        return not message and not artifact_ids

    @staticmethod
    def parse_inputs(inputs: list[str]) -> ProcessTaskInput:
        loaded = json.loads(inputs[0])
        # continue_as_new carries ProcessTaskInput through Temporal's data converter, not this
        # JSON path, but reconstruct resumed_sandbox anyway so a manual re-start keeps it.
        resumed = loaded.get("resumed_sandbox")
        if resumed and isinstance(resumed.get("babysit_journal"), dict):
            # ResumedSandboxState(**resumed) would leave this nested dataclass a plain dict,
            # which later blows up when the babysit poll calls .attention() on it.
            resumed = {**resumed, "babysit_journal": BabysitJournal(**resumed["babysit_journal"])}
        return ProcessTaskInput(
            run_id=loaded["run_id"],
            create_pr=loaded.get("create_pr", True),
            slack_thread_context=loaded.get("slack_thread_context"),
            posthog_mcp_scopes=loaded.get("posthog_mcp_scopes", "read_only"),
            prewarmed=loaded.get("prewarmed", False),
            initial_message=(
                PendingFollowup(**loaded["initial_message"])
                if isinstance(loaded.get("initial_message"), dict)
                else None
            ),
            resumed_sandbox=ResumedSandboxState(**resumed) if resumed else None,
        )

    async def _wait_for_task_external_event(self):
        await workflow.wait_condition(
            lambda: (
                self._task_completed
                or self._sandbox_gone
                or self._heartbeat_received
                or self._client_activity_received
                or self._turn_ended_received
                or self._has_dispatchable_followup()
            )
        )
        if self._sandbox_gone and not self._task_completed:
            return TaskEvent.SANDBOX_GONE
        return TaskEvent.SIGNAL_RECEIVED

    def _has_dispatchable_followup(self) -> bool:
        if self._active_followup_task is None:
            return self._pending_followup is not None or bool(self._pending_followups)
        if self._active_followup_task.done():
            return True
        return any(followup.steer for followup in self._pending_followups)

    def _pop_next_followup(self, *, steer_only: bool = False) -> PendingFollowup | None:
        if not steer_only and self._pending_followup is not None:
            followup = self._pending_followup
            self._pending_followup = None
            return followup
        for index, followup in enumerate(self._pending_followups):
            if not steer_only or followup.steer:
                return self._pending_followups.pop(index)
        return None

    def _insert_followup_in_arrival_order(self, followup: PendingFollowup) -> None:
        for index, pending in enumerate(self._pending_followups):
            if pending.sequence > followup.sequence:
                self._pending_followups.insert(index, followup)
                return
        self._pending_followups.append(followup)

    async def _dispatch_next_followup(self) -> bool:
        if self._active_followup_task is not None:
            if self._active_followup_task.done():
                task = self._active_followup_task
                self._active_followup_task = None
                await task
                return True
            followup = self._pop_next_followup(steer_only=True)
            if followup is None:
                return False
            await self._dispatch_followup(followup)
            return True

        followup = self._pop_next_followup()
        if followup is None:
            return False
        self._active_followup_task = asyncio.create_task(self._dispatch_followup(followup))
        return True

    async def _dispatch_followup(self, followup: PendingFollowup) -> None:
        self._last_active_time = workflow.now()
        self._first_user_message_received = True
        self._ci_idle_skips = 0
        if self._should_skip_followup(followup.message, followup.artifact_ids):
            workflow.logger.warning(
                "empty_followup_skipped",
                extra={"run_id": self.context.run_id},
            )
            return
        another_member = (
            followup.actor_user_id is not None and followup.actor_user_id != self.context.task_created_by_id
        )
        persist_was_enabled = self._agent_memory_persist_enabled
        if another_member and persist_was_enabled:
            # Files written during another member's turn stay in the sandbox, so it never persists again.
            # A persist still running must finish before the message reaches the agent, or it could
            # read files from that turn.
            self._agent_memory_persist_enabled = False
            await self._drain_agent_memory_persist_task()
        if (
            _check_switch_model_from_message_patch()
            and followup.message
            and not followup.steer
            and self.context.origin_product == "posthog_ai"
        ):
            await self._switch_model_from_message(
                SwitchModelFromMessageInput(
                    run_id=self.context.run_id,
                    message=followup.message,
                    actor_user_id=followup.actor_user_id,
                )
            )
        outcome = await self._send_followup_to_sandbox(
            message=followup.message,
            artifact_ids=followup.artifact_ids,
            actor_user_id=followup.actor_user_id,
            message_id=followup.message_id,
            context=followup.context,
            steer=followup.steer,
        )
        # The persist activity refuses to save the creator's memory once someone else steers the run.
        # A declined steer drives no turn, so it leaves the actor alone until its fallback delivery.
        # An actorless follow-up (a Slack member with no PostHog user) keeps the last known actor, so
        # it cannot re-enable persistence as the creator.
        steer_declined = followup.steer and outcome == STEER_DECLINED_OUTCOME
        if steer_declined:
            self._agent_memory_persist_enabled = persist_was_enabled
        elif followup.actor_user_id is not None:
            self._agent_memory_last_actor_user_id = followup.actor_user_id
        if followup.steer and outcome == STEER_DECLINED_OUTCOME:
            self._insert_followup_in_arrival_order(
                PendingFollowup(
                    message=followup.message,
                    artifact_ids=followup.artifact_ids,
                    actor_user_id=followup.actor_user_id,
                    message_id=followup.message_id,
                    context=followup.context,
                    sequence=followup.sequence,
                ),
            )

    async def _switch_model_from_message(self, input: SwitchModelFromMessageInput) -> None:
        # Best effort: the message goes out on the current model when the switch fails.
        try:
            await workflow.execute_activity(
                switch_model_from_message,
                input,
                start_to_close_timeout=_SWITCH_MODEL_FROM_MESSAGE_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except temporalio.exceptions.ActivityError:
            workflow.logger.warning("switch_model_from_message_failed", extra={"run_id": input.run_id})

    async def _finish_active_followup(self) -> None:
        self._shutting_down = True
        if self._completion_status == "cancelled":
            self._pending_followup = None
            self._pending_followups.clear()
            if self._active_followup_task is not None:
                task = self._active_followup_task
                self._active_followup_task = None
                await self._cancel_relay(task)
            return

        while True:
            if self._active_followup_task is not None:
                task = self._active_followup_task
                self._active_followup_task = None
                await task

            if self._pending_followup is None and not self._pending_followups:
                return

            followup = self._pop_next_followup()
            if followup is not None:
                await self._dispatch_followup(followup)

    async def _wait_for_inactivity(self, timeout: timedelta = INACTIVITY_TIMEOUT):
        if self._last_active_time is None:
            self._last_active_time = workflow.now()
        remaining = timeout - (workflow.now() - self._last_active_time)
        if remaining.total_seconds() > 0:
            await workflow.sleep(remaining.total_seconds())
        return TaskEvent.TIMEOUT_REACHED

    async def _wait_for_max_run_duration(self, cap: timedelta):
        """Hard wall-clock cap, measured from the chain start and never reset by heartbeats.

        The inactivity timer restarts on every heartbeat, so a wedged-but-heartbeating
        agent never trips it; this ceiling catches that case. The anchor comes from
        `_chain_start_time`, which survives continue_as_new; both it and
        `workflow.info().start_time` are deterministic across replays, so recomputing the
        remaining time on each loop iteration is replay-safe.
        """
        elapsed = workflow.now() - self._chain_start_time()
        remaining = (cap - elapsed).total_seconds()
        if remaining > 0:
            await workflow.sleep(remaining)
        return TaskEvent.MAX_DURATION_REACHED

    async def _wait_for_ci_follow_up(self):
        if self._last_active_time:
            elapsed = workflow.now() - self._last_active_time
            remaining = CI_FOLLOW_UP_DELAY - elapsed
            if remaining.total_seconds() > 0:
                workflow.logger.info(
                    "Waiting for CI follow-up event",
                    extra={
                        "run_id": self.context.run_id,
                        "repetitions": self._ci_repetitions,
                        "delay_seconds": remaining.total_seconds(),
                    },
                )
                await workflow.sleep(remaining.total_seconds())
        else:
            await workflow.sleep(CI_FOLLOW_UP_DELAY.total_seconds())
        return TaskEvent.CI_FOLLOW_UP

    def _self_driving_quota_recheck_scheduled(self) -> bool:
        if not self._self_driving_quota_checks_active or self._context is None:
            return False
        if (self.context.state or {}).get("self_driving_funding", {}).get("funding") == "trial" and workflow.patched(
            "self-driving-trial-quota-rechecks"
        ):
            return True
        return (
            self._self_driving_quota_checks_active
            and self._context is not None
            and self.context.origin_product == _ORIGIN_PRODUCT_SIGNAL_REPORT
            and (self.context.state or {}).get("billing_product") != "posthog_ai"
            # Research / repo-selection / custom-agent sessions run with create_pr=False and can
            # never open the billable PR; rechecking them would let the quota gate cancel
            # in-flight research.
            and self.context.create_pr
        )

    def _record_sandbox_deadline(self, created: CreateSandboxForRepositoryOutput) -> None:
        """Remember when the provider will kill this sandbox, so the run can snapshot first.

        A fresh sandbox is a fresh clock, so the previous one's snapshot state does not carry
        over. Histories recorded before the activity reported a deadline decode ``None`` here,
        which leaves the timer unscheduled and keeps their replays command-for-command
        identical.
        """
        self._sandbox_ttl_snapshot_taken = False
        self._sandbox_ttl_expires_at = (
            datetime.fromisoformat(created.ttl_expires_at) if created.ttl_expires_at else None
        )
        if self._sandbox_ttl_expires_at is not None:
            workflow.logger.info(
                "sandbox_deadline_recorded",
                extra={
                    "run_id": self.context.run_id,
                    "sandbox_id": created.sandbox_id,
                    "ttl_expires_at": created.ttl_expires_at,
                },
            )

    def _sandbox_deadline_snapshot_scheduled(self) -> bool:
        """Whether a pre-deadline snapshot is still worth waiting for.

        Only interactive runs on resume snapshots: everything else has nothing to restore, so
        the snapshot would cost provider time for a session no one can pick back up.
        """
        return (
            self._sandbox_ttl_expires_at is not None
            and not self._sandbox_ttl_snapshot_taken
            and self._context is not None
            and self._context.mode == "interactive"
            and self._context.use_modal_resume_snapshots
        )

    def _sandbox_rotation_block_reason(self) -> str | None:
        """Why this run may not move onto a replacement sandbox, or None when it may.

        Only while nothing is in flight: rotation restores a filesystem snapshot, so a turn
        underway would be cut off mid-thought with no way to resume it. A delivery that has
        not yet produced an active-state signal counts as in flight too, which is why the
        follow-up task is checked alongside the agent's own state.

        An open turn blocks rotation even when `_agent_active` is None. A delivered follow-up
        resets `_agent_active` to None, and the relay only re-signals active on its own
        False-to-True transition, so a follow-up delivered while the agent already works
        leaves `_agent_active` at None for the rest of that turn.

        The reason is what tells a rollout whether rotation is idle-gated out of the runs that
        need it most, so it is a metric label rather than a log line.
        """
        if self._context is None or not self._context.sandbox_rotation_enabled:
            return "flag_disabled"
        if self._agent_active:
            return "agent_active"
        if self._end_of_turn_received is False:
            return "turn_open"
        if self._active_followup_task is not None and not self._active_followup_task.done():
            return "followup_in_flight"
        if self._task_completed:
            return "run_completed"
        if not self._sandbox_rotation_idle:
            return "agent_activity"
        return None

    async def _wait_for_sandbox_deadline(self) -> TaskEvent:
        """Wake up shortly before the provider kills the sandbox.

        Fires immediately when the lead time has already passed, which is the case a
        continuation inherits, so a late-hydrated deadline still gets its snapshot.
        """
        assert self._sandbox_ttl_expires_at is not None
        remaining = (self._sandbox_ttl_expires_at - SANDBOX_TTL_SNAPSHOT_LEAD) - workflow.now()
        if remaining.total_seconds() > 0:
            await workflow.sleep(remaining.total_seconds())
        return TaskEvent.SANDBOX_TTL_APPROACHING

    def _sandbox_limit_scheduled(self) -> bool:
        return (
            self._sandbox_ttl_expires_at is not None
            and self._sandbox_ttl_snapshot_taken
            and workflow.patched(_PATCH_ID_END_RUN_AT_SANDBOX_LIMIT)
        )

    def _can_end_before_sandbox_limit(self) -> bool:
        return (
            self._sandbox_ttl_snapshot_saved
            and self._sandbox_rotation_block_reason() is None
            and self._pending_followup is None
            and not self._pending_followups
        )

    async def _wait_for_sandbox_limit(self) -> TaskEvent:
        assert self._sandbox_ttl_expires_at is not None
        remaining = self._sandbox_ttl_expires_at - workflow.now()
        if remaining.total_seconds() > 0 and not self._can_end_before_sandbox_limit():
            await workflow.sleep(remaining.total_seconds())
        return TaskEvent.SANDBOX_TTL_REACHED

    async def _wait_for_quota_recheck(self):
        if self._self_driving_quota_next_check_at is None:
            self._self_driving_quota_next_check_at = workflow.now() + SELF_DRIVING_QUOTA_RECHECK_INTERVAL
        remaining = self._self_driving_quota_next_check_at - workflow.now()
        if remaining.total_seconds() > 0:
            await workflow.sleep(remaining.total_seconds())
        return TaskEvent.QUOTA_RECHECK

    def _describe_wait(self, *, warm_idle: bool, ci_follow_up_scheduled: bool, inactivity_timeout: timedelta) -> str:
        """Human-readable summary of what the loop is blocked on, for the Temporal UI.

        The loop blocks on bare `workflow.sleep` timers (CI follow-up, inactivity), which render
        as unlabeled Timer events — indistinguishable from a hang at a glance. This names the wait.
        """
        if warm_idle:
            return "⏳ Warm sandbox idle — waiting for the first user message."

        timeout_min = max(1, round(inactivity_timeout.total_seconds() / 60))
        if not ci_follow_up_scheduled:
            return f"⏳ Waiting for the agent to finish or send an update (inactivity timeout {timeout_min}m)."

        next_check = CI_FOLLOW_UP_DELAY
        if self._last_active_time:
            remaining = CI_FOLLOW_UP_DELAY - (workflow.now() - self._last_active_time)
            if remaining > timedelta(0):
                next_check = remaining
        next_min = max(1, round(next_check.total_seconds() / 60))
        return (
            f"⏳ Waiting for the agent, or to re-check the PR's CI in ~{next_min}m "
            f"(CI follow-up {self._ci_repetitions + 1}/{MAX_CI_REPETITIONS}; inactivity timeout {timeout_min}m)."
        )

    async def _wait_for_event(self) -> TaskEvent:
        warm_idle = self._prewarmed and not self._first_user_message_received

        ci_follow_up_scheduled = (
            not warm_idle
            and self._context is not None
            and self._context.create_pr
            and self._context.pr_loop_enabled
            and self._ci_repetitions < MAX_CI_REPETITIONS
            and self._ci_idle_skips < MAX_CI_IDLE_SKIPS
        )
        # When CI follow-up is scheduled, the inactivity timer must outlive
        # CI_FOLLOW_UP_DELAY. The testing-only `TASKS_INACTIVITY_TIMEOUT_SECONDS`
        # env var bypasses the floor, but only when explicitly set AND short —
        # so a misconfigured large value still respects the CI floor.
        base_timeout = self.context.inactivity_timeout()
        ci_follow_up_floor = CI_FOLLOW_UP_DELAY + timedelta(minutes=1)
        testing_override_active = bool(settings.TASKS_INACTIVITY_TIMEOUT_SECONDS) and (
            base_timeout < ci_follow_up_floor
        )
        if warm_idle:
            inactivity_timeout = min(WARM_IDLE_TIMEOUT, base_timeout)
        elif ci_follow_up_scheduled and not testing_override_active:
            inactivity_timeout = max(base_timeout, ci_follow_up_floor)
        else:
            inactivity_timeout = base_timeout
        if self._end_of_turn_received is False and not testing_override_active:
            inactivity_timeout = max(inactivity_timeout, timedelta(seconds=IN_FLIGHT_TURN_IDLE_TIMEOUT_SECONDS))

        workflow.set_current_details(
            self._describe_wait(
                warm_idle=warm_idle,
                ci_follow_up_scheduled=ci_follow_up_scheduled,
                inactivity_timeout=inactivity_timeout,
            )
        )

        possible_events: list[asyncio.Task[TaskEvent]] = [
            asyncio.create_task(self._wait_for_task_external_event()),
            asyncio.create_task(self._wait_for_inactivity(inactivity_timeout)),
        ]
        # Hard wall-clock cap, independent of the heartbeat-reset inactivity timer.
        # None means the run is exempt (interactive sessions a human may keep open for hours).
        max_run_duration = self.context.max_run_duration()
        if max_run_duration is not None:
            possible_events.append(asyncio.create_task(self._wait_for_max_run_duration(max_run_duration)))
        if self._sandbox_deadline_snapshot_scheduled():
            possible_events.append(asyncio.create_task(self._wait_for_sandbox_deadline()))
        if self._sandbox_limit_scheduled():
            possible_events.append(asyncio.create_task(self._wait_for_sandbox_limit()))
        if ci_follow_up_scheduled:
            possible_events.append(asyncio.create_task(self._wait_for_ci_follow_up()))
        if not warm_idle and self._self_driving_quota_recheck_scheduled():
            possible_events.append(asyncio.create_task(self._wait_for_quota_recheck()))
        done, pending = await workflow.wait(possible_events, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        pending_tasks_results = await asyncio.gather(
            *pending, return_exceptions=True
        )  # Ensure all pending tasks are cancelled
        for task in self._completed_events_in_priority_order(done):
            if task.exception():
                workflow.logger.warning(
                    "Event wait task failed",
                    extra={
                        "run_id": self.context.run_id,
                        "error": str(task.exception()),
                    },
                )
                continue
            return task.result()
        for task_result in pending_tasks_results:
            if isinstance(task_result, Exception):
                workflow.logger.warning(
                    "Pending event wait task failed during cancellation",
                    extra={
                        "run_id": self.context.run_id,
                        "error": str(task_result),
                    },
                )
            if isinstance(task_result, TaskEvent):
                workflow.logger.info(
                    "Pending event wait task completed during cancellation",
                    extra={
                        "run_id": self.context.run_id,
                        "event": task_result.value,
                    },
                )
                return task_result
        raise RuntimeError("No event was completed successfully")

    @staticmethod
    def _completed_events_in_priority_order(done: Iterable[asyncio.Task[TaskEvent]]) -> list[asyncio.Task[TaskEvent]]:
        return sorted(
            done,
            key=lambda task: task.exception() is None and task.result() == TaskEvent.TIMEOUT_REACHED,
        )

    async def _should_run_ci_follow_up(self) -> CIFollowUpDecision:
        """Check whether a CI follow-up message should be sent to the agent.

        Returns "fire" when the PR has changed and the agent should act,
        "skip" when the PR exists but hasn't changed (or is closed), and
        "no_pr" when no PR was created — the caller should stop the CI
        loop entirely in that case.

        This is safe because the CI timer only fires after the agent has
        been idle for the full CI_FOLLOW_UP_DELAY (heartbeats preempt
        and restart the timer). By the time we reach this check, the
        agent has finished working — if no PR exists at this point, one
        won't appear later.
        """
        if self.context.pr_babysit_enabled:
            decision = await self._should_run_babysit_follow_up()
            increment_pr_babysit_decision(decision.value)
            return decision
        pr_context = await workflow.execute_activity(
            get_pr_context,
            GetPrContextInput(context=self.context),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if not pr_context:
            workflow.logger.info(
                "PR context is missing, stopping CI follow-up loop",
                extra={"run_id": self.context.run_id},
            )
            return CIFollowUpDecision.NO_PR
        if pr_context.pr_url and not self._pr_progress_emitted:
            await self._emit_pr_opened_progress(pr_context.pr_url)
        if pr_context.pr_state in ("closed", "merged"):
            workflow.logger.info(
                "PR is closed, skipping CI follow-up",
                extra={
                    "run_id": self.context.run_id,
                    "pr_url": pr_context.pr_url,
                    "pr_state": pr_context.pr_state,
                },
            )
            return CIFollowUpDecision.SKIP
        if pr_context.merge_queue_push_would_eject:
            workflow.logger.info(
                "PR is in the merge queue, skipping CI follow-up",
                extra={"run_id": self.context.run_id, "pr_url": pr_context.pr_url},
            )
            return CIFollowUpDecision.WAIT
        fingerprint_changed = self._pr_fingerprint != pr_context.fingerprint
        idle = CIFollowUpDecision.WAIT if pr_context.ci_status == "pending" else CIFollowUpDecision.SKIP
        if not ci_follow_up_actionable_gate():
            # Legacy replay path: any fingerprint change fires; feedback is not consulted.
            if not fingerprint_changed:
                return idle
            self._pr_fingerprint = pr_context.fingerprint
            return CIFollowUpDecision.FIRE
        # New unresolved review threads are feedback for the agent, and comparing
        # against the last-seen count means its own thread replies (which never
        # resolve anything) can't re-trigger it.
        new_feedback = pr_context.unresolved_threads > self._pr_unresolved_threads
        self._pr_unresolved_threads = pr_context.unresolved_threads
        if not fingerprint_changed and not new_feedback:
            workflow.logger.info(
                "PR context has not changed, skipping CI follow-up",
                extra={
                    "run_id": self.context.run_id,
                    "pr_url": pr_context.pr_url,
                    "pr_state": pr_context.pr_state,
                },
            )
            return idle
        self._pr_fingerprint = pr_context.fingerprint
        fire = (fingerprint_changed and is_pr_actionable(pr_context)) or new_feedback
        workflow.logger.info(
            "PR context has changed, deciding CI follow-up",
            extra={
                "run_id": self.context.run_id,
                "pr_url": pr_context.pr_url,
                "pr_state": pr_context.pr_state,
                "ci_status": pr_context.ci_status,
                "changes_requested": pr_context.changes_requested,
                "unresolved_threads": pr_context.unresolved_threads,
                "new_feedback": new_feedback,
                "fire": fire,
            },
        )
        return CIFollowUpDecision.FIRE if fire else idle

    async def _emit_pr_opened_progress(self, pr_url: str) -> None:
        # First time we observe a PR: surface "Opened pull request" + "Keeping CI green" so the UI moves
        # past "Started agent". The url rides the "pr" step's detail; the frontend turns it into the CTA.
        self._pr_progress_emitted = True
        await self._emit_progress("pr", "completed", "Opened pull request", "setup", detail=pr_url)
        await self._emit_progress("ci", "in_progress", "Keeping CI green", "setup")

    def _start_dev_stack_preview(self, sandbox_id: str) -> "asyncio.Task[None] | None":
        repository = self.context.repository
        if not repository:
            return None
        return asyncio.ensure_future(self._run_dev_stack_preview(sandbox_id, repository))

    async def _run_dev_stack_preview(self, sandbox_id: str, repository: str) -> None:
        try:
            output = await workflow.execute_activity(
                start_dev_stack_preview,
                StartDevStackPreviewInput(
                    context=self.context,
                    sandbox_id=sandbox_id,
                    repository=repository,
                ),
                start_to_close_timeout=timedelta(minutes=3),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception:
            workflow.logger.warning(
                "Could not start the dev stack preview",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
            )
            await self._emit_progress("preview", "failed", "Preview didn't start", "setup")
            return
        if not output.started:
            return
        self._preview_progress_open = True
        try:
            await workflow.execute_activity(
                wait_dev_stack_preview,
                WaitDevStackPreviewInput(context=self.context, sandbox_id=sandbox_id),
                start_to_close_timeout=_DEV_STACK_PREVIEW_WAIT_TIMEOUT,
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except Exception:
            workflow.logger.warning(
                "Gave up waiting for the dev stack preview",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
            )
        self._preview_progress_open = False

    async def _close_dev_stack_preview_progress(self) -> None:
        if not self._preview_progress_open:
            return
        self._preview_progress_open = False
        await self._emit_progress("preview", "failed", "Preview didn't start", "setup")

    async def _should_run_babysit_follow_up(self) -> CIFollowUpDecision:
        self._pending_babysit = None
        snapshot = await workflow.execute_activity(
            get_pr_babysit_snapshot,
            GetPrBabysitSnapshotInput(context=self.context),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if not snapshot:
            workflow.logger.info(
                "PR context is missing, stopping CI follow-up loop",
                extra={"run_id": self.context.run_id},
            )
            return CIFollowUpDecision.NO_PR
        if snapshot.pr_url and not self._pr_progress_emitted:
            await self._emit_pr_opened_progress(snapshot.pr_url)
        if snapshot.is_terminal:
            workflow.logger.info(
                "PR reached a terminal state, stopping CI follow-up loop",
                extra={
                    "run_id": self.context.run_id,
                    "pr_url": snapshot.pr_url,
                    "pr_state": snapshot.pr_state,
                },
            )
            label = "PR merged" if snapshot.pr_state == "merged" else "PR closed"
            await self._emit_progress("ci", "completed", label, "setup")
            return CIFollowUpDecision.TERMINAL
        if snapshot.merge_queue_push_would_eject:
            # The journal stays untouched, so the feedback waits for the next tick after the PR
            # leaves the queue instead of being marked handled.
            workflow.logger.info(
                "PR is in the merge queue, skipping CI follow-up",
                extra={"run_id": self.context.run_id, "pr_url": snapshot.pr_url},
            )
            return CIFollowUpDecision.WAIT
        attention = self._babysit_journal.attention(snapshot)
        if attention.is_empty:
            if (
                self._last_turn_succeeded
                and self._end_of_turn_received is True
                and self._agent_active is False
                and self._pending_followup is None
                and not self._pending_followups
                and not self._task_completed
                and snapshot.can_mark_ready
            ):
                try:
                    changed = await workflow.execute_activity(
                        mark_pr_ready,
                        MarkPrReadyInput(context=self.context, snapshot=snapshot),
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=RetryPolicy(maximum_attempts=1),
                    )
                except temporalio.exceptions.ActivityError:
                    workflow.logger.exception(
                        "task_pr_auto_ready_activity_failed", extra={"run_id": self.context.run_id}
                    )
                    changed = False
                if changed:
                    await self._emit_progress("pr", "completed", "PR ready for review", "setup", detail=snapshot.pr_url)
            workflow.logger.info(
                "PR has nothing needing attention, skipping CI follow-up",
                extra={
                    "run_id": self.context.run_id,
                    "pr_url": snapshot.pr_url,
                    "pr_state": snapshot.pr_state,
                    "head_sha": snapshot.head_sha,
                },
            )
            return CIFollowUpDecision.WAIT if snapshot.ci_status == "pending" else CIFollowUpDecision.SKIP
        self._pending_babysit = _BabysitDispatch(snapshot=snapshot, attention=attention)
        workflow.logger.info(
            "PR needs attention, dispatching CI follow-up",
            extra={
                "run_id": self.context.run_id,
                "pr_url": snapshot.pr_url,
                "pr_state": snapshot.pr_state,
                "head_sha": snapshot.head_sha,
                "failing_checks": len(attention.failing_checks),
                "threads": len(attention.threads),
                "comments": len(attention.comments),
                "conflict": attention.conflict,
            },
        )
        return CIFollowUpDecision.FIRE

    async def _dispatch_ci_follow_up(self) -> None:
        self._ci_repetitions += 1
        pending = self._pending_babysit
        if pending is None:
            ci_message = self.context.ci_prompt or DEFAULT_CI_MESSAGE
        else:
            ci_message = build_wake_prompt(
                pending.snapshot.pr_url,
                pending.attention,
                extra_instructions=self.context.ci_prompt,
            )
        self._last_active_time = workflow.now()
        await self._send_followup_to_sandbox(ci_message, [], user_originated=False)
        if pending is not None:
            # Record only what the prompt rendered; items past the render caps stay unrecorded
            # so a later tick delivers them instead of silently marking them handled.
            dispatched = pending.attention.capped(MAX_RENDERED_THREADS, MAX_RENDERED_COMMENTS)
            self._babysit_journal = self._babysit_journal.record(pending.snapshot, dispatched)
            self._pending_babysit = None

    @workflow.run
    async def run(self, input: ProcessTaskInput) -> ProcessTaskOutput:
        if (
            input.resumed_sandbox is None
            and workflow.in_workflow()
            and workflow.patched(_PATCH_ID_SHARED_STARTUP_TIMING)
        ):
            self._startup_worker_started_at = workflow.now()
        sandbox_id = None
        sandbox_cleaned = False
        run_stream_completed = False
        timeout_event: Optional[TaskEvent] = None
        # Handing the live sandbox to the next execution — the finally must not tear it down.
        continuing_as_new = False
        run_id = input.run_id
        self._stream_generation = (
            input.resumed_sandbox.stream_generation if input.resumed_sandbox else input.stream_generation
        )
        self._sandbox_id_for_cleanup = (
            input.resumed_sandbox.sandbox_id
            if input.resumed_sandbox
            and (not workflow.in_workflow() or workflow.patched("tasks-resume-cleanup-before-context"))
            else None
        )
        self._run_id_for_cleanup = run_id
        self._slack_thread_context = input.slack_thread_context
        # Taken off the context, so the mention rides in the first turn's relay only, not in every
        # later payload that carries the context.
        if self._slack_thread_context and "person_message" in self._slack_thread_context:
            self._slack_thread_context = dict(self._slack_thread_context)
            self._opening_person_message = self._slack_thread_context.pop("person_message")
        self._prewarmed = input.prewarmed
        credential_refresh_task: asyncio.Task[None] | None = None
        preview_task: asyncio.Task[None] | None = None
        agent_shadow_task: asyncio.Task[None] | None = None
        self._agent_boot_interaction_telemetry_enabled = input.resumed_sandbox is None
        try:
            self._context = await self._get_task_processing_context(input)
            if self._stream_generation is not None:
                self._context.stream_generation = self._stream_generation
            if self._startup_worker_started_at is not None:
                self._startup_context_loaded_at = workflow.now()
            self._posthog_mcp_scopes = input.posthog_mcp_scopes
            # A local-environment run is driven by the user's desktop agent — QUEUED does not
            # mean "awaiting a cloud workflow". Executing it here would boot a sandbox the repo
            # was never cloned into and, once the attempts burn out, stomp the live local
            # session's status. Refuse without touching the run.
            if self.context.environment == "local":
                workflow.logger.warning(
                    "Refusing to process local-environment run in cloud workflow",
                    extra={"run_id": run_id, "task_id": self.context.task_id},
                )
                return ProcessTaskOutput(
                    success=False,
                    error="Run environment is 'local' (desktop-driven); refusing to execute it as a cloud workflow",
                )
            # The patch check comes first so a pre-patch history records no marker and no persist.
            self._agent_memory_persist_enabled = _check_persist_agent_memory_patch() and self._agent_memory_eligible(
                input.resumed_sandbox
            )
            if input.resumed_sandbox is None:
                self._dev_stack_preview_enabled = self.context.dev_stack_preview_enabled
                sandbox_id, sandbox_url, sandbox_connect_token = await self._provision_and_start_agent(input, run_id)
                if (
                    workflow.patched("tasks-agent-egress-observation")
                    and self.context.agent_egress_observation_config
                    and (
                        self._agent_egress_observation_task is None
                        or (
                            not self._git_egress_required()
                            and not workflow.patched("agent-egress-independent-api-readiness")
                        )
                    )
                ):
                    self._agent_egress_observation_task = asyncio.create_task(self._observe_egress(sandbox_id))
                if self._agent_shadow_launched:
                    agent_shadow_task = asyncio.create_task(self._collect_agent_shadow_result(sandbox_id))
            else:
                # continue_as_new continuation — re-attach to the running sandbox, skip setup.
                self._restore_resumed_state(input.resumed_sandbox)
                sandbox_id = input.resumed_sandbox.sandbox_id
                self._sandbox_id_for_cleanup = sandbox_id
                sandbox_url = input.resumed_sandbox.sandbox_url
                sandbox_connect_token = input.resumed_sandbox.connect_token
                self._sandbox_jwt_kid = input.resumed_sandbox.jwt_kid
                if self.context.agent_egress_maintain_for_run and workflow.patched("agent-egress-enrollment-handoff"):
                    self._agent_egress_observation_task = asyncio.create_task(self._observe_egress(sandbox_id))
                workflow.logger.info(
                    "process_task_resumed_after_continue_as_new",
                    extra={"run_id": run_id, "sandbox_id": sandbox_id},
                )
            self._sandbox_url = sandbox_url
            self._sandbox_connect_token = sandbox_connect_token

            relay_task: asyncio.Task[None] | None = self._spawn_event_relay(
                sandbox_url, sandbox_connect_token, sandbox_id
            )

            credential_refresh_task = self._spawn_credential_refresh(sandbox_id)

            if self._dev_stack_preview_enabled:
                preview_task = self._start_dev_stack_preview(sandbox_id)

            # A continuation already delivered the first user message in a prior execution.
            if input.resumed_sandbox is None and input.initial_message is not None:
                self._pending_followups.append(input.initial_message)
                await self._dispatch_next_followup()
            elif input.resumed_sandbox is None and self._should_forward_pending_user_message():
                # A non-interactive agent starts its first turn on boot, before any event arrives.
                self._end_of_turn_received = False
                await self._forward_pending_user_message()

            # Wait for completion signal or inactivity timeout.
            # Heartbeat signals reset the inactivity timer, keeping the workflow alive
            # as long as the agent is actively producing logs.
            while not self._task_completed:
                if self._should_continue_as_new(sandbox_id):
                    assert sandbox_id is not None
                    continuing_as_new = True
                    workflow.logger.info(
                        "process_task_continue_as_new",
                        extra={
                            "run_id": run_id,
                            "sandbox_id": sandbox_id,
                            "history_length": workflow.info().get_current_history_length(),
                        },
                    )
                    # Stop the background loops but leave the sandbox for the next execution.
                    for task in (
                        relay_task,
                        credential_refresh_task,
                        preview_task,
                        agent_shadow_task,
                        self._agent_memory_persist_task,
                    ):
                        if task is not None:
                            await self._cancel_relay(task)
                    await self._flush_boot_telemetry_tasks()
                    await self._flush_pending_progress_activities()
                    await self._stop_egress_observation()
                    workflow.continue_as_new(self._build_resumed_input(input, sandbox_id))
                event = await self._wait_for_event()
                self._schedule_agent_memory_persist(sandbox_id)
                match event:
                    case TaskEvent.TIMEOUT_REACHED:
                        timeout_event = event
                        break
                    case TaskEvent.MAX_DURATION_REACHED:
                        workflow.logger.warning(
                            "max_run_duration_reached",
                            extra={"run_id": self.context.run_id},
                        )
                        timeout_event = event
                        break
                    case TaskEvent.CI_FOLLOW_UP:
                        workflow.logger.info(
                            "CI follow-up event triggered",
                            extra={"run_id": self.context.run_id, "repetitions": self._ci_repetitions},
                        )
                        follow_up_result = await self._should_run_ci_follow_up()
                        if (
                            not self._ci_resume_snapshot_created
                            # Both terminal outcomes end the CI loop, so a resume snapshot here is
                            # wasted — the teardown pass snapshots the same case with pruning.
                            and follow_up_result not in (CIFollowUpDecision.NO_PR, CIFollowUpDecision.TERMINAL)
                            and self.context.mode == "interactive"
                            and self.context.use_modal_resume_snapshots
                        ):
                            self._ci_resume_snapshot_created = await self._create_resume_snapshot(
                                sandbox_id,
                                reason="ci_follow_up",
                                allow_pruning=False,
                            )
                        match follow_up_result:
                            case CIFollowUpDecision.FIRE:
                                workflow.set_current_details("🔁 Re-checking the PR's CI and nudging the agent.")
                                self._ci_resume_snapshot_created = False
                                self._ci_idle_skips = 0
                                await self._dispatch_ci_follow_up()
                            case CIFollowUpDecision.NO_PR | CIFollowUpDecision.TERMINAL:
                                # No PR will ever appear — stop the CI loop entirely.
                                self._ci_repetitions = MAX_CI_REPETITIONS
                            case CIFollowUpDecision.SKIP | CIFollowUpDecision.WAIT:
                                # Bound the next get_pr_context call to +CI_FOLLOW_UP_DELAY.
                                # Without this, _wait_for_ci_follow_up returns immediately
                                # whenever last_active_time is older than the delay, and the
                                # workflow tight-loops calling GET /repos/.../pulls/{n}.
                                self._last_active_time = workflow.now()
                                if follow_up_result == CIFollowUpDecision.SKIP and self.context.mode != "interactive":
                                    self._ci_idle_skips += 1
                            case _:
                                raise ValueError(f"Unknown CIFollowUpDecision: {follow_up_result}")
                    case TaskEvent.SANDBOX_TTL_APPROACHING:
                        self._sandbox_ttl_snapshot_taken = True
                        deadline_started_at = workflow.now()
                        workflow.logger.info(
                            "sandbox_deadline_snapshot_started",
                            extra={
                                "run_id": self.context.run_id,
                                "sandbox_id": sandbox_id,
                                "ttl_expires_at": (
                                    self._sandbox_ttl_expires_at.isoformat() if self._sandbox_ttl_expires_at else None
                                ),
                            },
                        )
                        rotated_sandbox_id: str | None = None
                        routing_restored = True
                        rotation_snapshot_saved = False
                        rotation_reason: str | None = (
                            "no_sandbox" if not sandbox_id else self._sandbox_rotation_block_reason()
                        )
                        if rotation_reason is None:
                            rotation = await self._rotate_sandbox_before_deadline(
                                sandbox_id, relay_task, credential_refresh_task
                            )
                            rotated_sandbox_id = rotation.sandbox_id
                            relay_task = rotation.relay_task
                            credential_refresh_task = rotation.credential_refresh_task
                            routing_restored = rotation.routing_restored
                            rotation_snapshot_saved = rotation.snapshot_saved
                            rotation_reason = rotation.reason
                        if rotated_sandbox_id:
                            sandbox_id = rotated_sandbox_id
                            if self._dev_stack_preview_enabled:
                                if preview_task is not None:
                                    await self._cancel_relay(preview_task)
                                preview_task = self._start_dev_stack_preview(sandbox_id)
                            await self._emit_progress(
                                step="sandbox_deadline",
                                status="completed",
                                label="Moved to a fresh sandbox",
                                group="sandbox-deadline",
                                detail="This session reached its sandbox time limit and carried on in a new one.",
                            )
                            deadline_outcome = "rotated"
                        else:
                            saved = rotation_snapshot_saved or bool(
                                sandbox_id
                                and await self._create_resume_snapshot(
                                    sandbox_id,
                                    reason="ttl_expiry",
                                    allow_pruning=False,
                                )
                            )
                            self._sandbox_ttl_snapshot_saved = saved
                            if not routing_restored:
                                detail = (
                                    "This run can't take more messages: moving it to a fresh sandbox failed "
                                    "part way. Start a new run to carry on."
                                    if saved
                                    else "This run can't take more messages, and the session could not be "
                                    "saved. Copy anything you still need from it."
                                )
                            elif saved:
                                detail = (
                                    "Sandboxes run for a fixed time and this one is near its limit. "
                                    "The session has been saved, so start a new run to pick it up."
                                )
                            else:
                                detail = (
                                    "Sandboxes run for a fixed time and this one is near its limit. "
                                    "The session could not be saved, so copy anything you still need from it."
                                )
                            await self._emit_progress(
                                step="sandbox_deadline",
                                status="in_progress" if saved and routing_restored else "failed",
                                label="This sandbox stops soon",
                                group="sandbox-deadline",
                                detail=detail,
                            )
                            if not routing_restored:
                                deadline_outcome = "routing_lost"
                            else:
                                deadline_outcome = "snapshot_only" if saved else "snapshot_failed"
                        await self._report_sandbox_deadline_outcome(
                            outcome=deadline_outcome,
                            reason=rotation_reason,
                            duration=workflow.now() - deadline_started_at,
                        )
                    case TaskEvent.QUOTA_RECHECK:
                        self._self_driving_quota_next_check_at = workflow.now() + SELF_DRIVING_QUOTA_RECHECK_INTERVAL
                        try:
                            quota_outcome = await workflow.execute_activity(
                                enforce_self_driving_run_quota,
                                EnforceSelfDrivingRunQuotaInput(
                                    run_id=self.context.run_id,
                                    task_id=self.context.task_id,
                                    team_id=self.context.team_id,
                                ),
                                start_to_close_timeout=timedelta(minutes=2),
                                retry_policy=RetryPolicy(maximum_attempts=2),
                            )
                        except Exception:
                            # A failed quota check must never kill a healthy run; the next
                            # recheck (or the quota cron) is the backstop.
                            workflow.logger.warning(
                                "Self-driving quota recheck activity failed, continuing",
                                extra={"run_id": self.context.run_id},
                            )
                            continue
                        if quota_outcome == SELF_DRIVING_QUOTA_STOP_CHECKING:
                            self._self_driving_quota_checks_active = False
                        elif quota_outcome == SELF_DRIVING_QUOTA_CANCELLED:
                            self._self_driving_quota_checks_active = False
                            # The cancel path already signalled complete_task; set the fields
                            # here as well so loop exit doesn't depend on signal delivery order.
                            if not self._task_completed:
                                self._completion_status = "cancelled"
                                self._completion_error = "Stopped automatically: the organization reached its self-driving pull request limit."
                                self._task_completed = True
                    case TaskEvent.SANDBOX_GONE:
                        await self._mark_sandbox_gone()
                    case TaskEvent.SANDBOX_TTL_REACHED:
                        workflow.logger.info(
                            "sandbox_limit_reached_without_rotation",
                            extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
                        )
                        await self._mark_sandbox_gone()
                    case TaskEvent.SIGNAL_RECEIVED:
                        if self._has_dispatchable_followup():
                            pending_followup_count = len(self._pending_followups) + (
                                1 if self._pending_followup is not None else 0
                            )
                            workflow.logger.info(
                                "Pending follow-up message received, sending to sandbox",
                                extra={
                                    "run_id": self.context.run_id,
                                    "pending_followup_count": pending_followup_count,
                                },
                            )
                        if await self._dispatch_next_followup():
                            continue

                        if self._heartbeat_received and not self._task_completed:
                            workflow.logger.info(
                                "Heartbeat received, resetting inactivity timer",
                                extra={"run_id": self.context.run_id},
                            )
                            self._heartbeat_received = False
                            self._client_activity_received = False
                            continue

                        if self._client_activity_received and not self._task_completed:
                            workflow.logger.info(
                                "Client activity received, resetting inactivity timer",
                                extra={"run_id": self.context.run_id},
                            )
                            self._client_activity_received = False
                            continue

                        # Re-arm the wait so the idle window drops back to the short one.
                        if self._turn_ended_received:
                            self._turn_ended_received = False
                            continue
                    case _:
                        raise ValueError(f"Unknown event type: {event}")

            # Cancel background loops as soon as the run ends, not just in `finally` —
            # a hang in the cleanup path below must not leave credential refresh running.
            await self._finish_active_followup()
            if relay_task is not None:
                await self._cancel_relay(relay_task)
            if credential_refresh_task is not None:
                await self._cancel_relay(credential_refresh_task)
                credential_refresh_task = None

            if self._task_completed:
                await self._update_task_run_status(
                    self._completion_status,
                    error_message=self._completion_error,
                    error_type=self._completion_error_type,
                    timeout_marker=self._completion_timeout_marker,
                    failed_activity_type=self._completion_failed_activity_type,
                    failed_activity_retry_state=self._completion_failed_activity_retry_state,
                )
            elif timeout_event == TaskEvent.MAX_DURATION_REACHED:
                status = "completed" if self._delivered_pr_watch_complete() else "failed"
                await self._update_task_run_status(status, timeout_marker=TIMED_OUT_WALL_CLOCK_STATE_KEY)
            elif timeout_event is not None and self._agent_lost_exit_is_failure():
                await self._update_task_run_status(
                    "failed", error_message=AGENT_LOST_ERROR_MESSAGE, timed_out_inactivity=True
                )
            elif timeout_event is not None:
                inactivity_status = "failed" if self._onboarding_exit_is_failure() else "completed"
                await self._update_task_run_status(inactivity_status, timed_out_inactivity=True)

            # Close out the keep-it-green step so a finished run doesn't show a still-spinning CI step.
            if self._pr_progress_emitted:
                await self._emit_progress("ci", "completed", "Keeping CI green", "setup")

            await self._post_slack_update()

            return ProcessTaskOutput(
                success=True,
                task_result=None,
                error=None,
                sandbox_id=sandbox_id,
            )

        except asyncio.CancelledError:
            current_sandbox_id = sandbox_id or self._sandbox_id_for_cleanup
            if self._context:
                if self._current_progress_step is not None:
                    failed_step, failed_label, failed_group = self._current_progress_step
                    await self._emit_progress(
                        failed_step,
                        "failed",
                        failed_label,
                        failed_group,
                        detail="Cancelled",
                    )
                await self._track_workflow_event(
                    "task_run_cancelled",
                    {
                        "run_id": run_id,
                        "task_id": self.context.task_id,
                        "repository": self.context.repository,
                        "team_id": self.context.team_id,
                    },
                )
            await self._update_task_run_status("cancelled", run_id=run_id)
            if current_sandbox_id:
                await self._cleanup_sandbox(
                    current_sandbox_id,
                    complete_stream=True,
                )
                run_stream_completed = True
                sandbox_id = None
                self._sandbox_id_for_cleanup = None
            raise

        except _TaskCompletedDuringSandboxCreation:
            await self._update_task_run_status(
                self._completion_status,
                error_message=self._completion_error,
                error_type=self._completion_error_type,
                timeout_marker=self._completion_timeout_marker,
                failed_activity_type=self._completion_failed_activity_type,
                failed_activity_retry_state=self._completion_failed_activity_retry_state,
            )
            if self._context:
                await self._post_slack_update()
            return ProcessTaskOutput(
                success=True,
                task_result=None,
                error=None,
                sandbox_id=None,
            )

        except Exception as e:
            current_sandbox_id = sandbox_id or self._sandbox_id_for_cleanup
            # str(ActivityError) is Temporal's opaque "Activity task failed" wrapper; Slack and
            # the UI show the persisted message, so surface the cause instead.
            cause = e.cause if isinstance(e, temporalio.exceptions.ActivityError) else None
            cause_message = getattr(cause, "message", None) or (str(cause) if cause is not None else None)
            error_type = _failure_error_type(cause, e)
            error_message = truncate_error_message(cause_message or str(e))
            activity_error = self._activity_error_properties(e)
            if self._context:
                if self._current_progress_step is not None:
                    failed_step, failed_label, failed_group = self._current_progress_step
                    await self._emit_progress(
                        failed_step,
                        "failed",
                        failed_label,
                        failed_group,
                        detail=error_message[:200],
                    )
                # Metrics and logs only: the status-update activity below owns the
                # task_run_failed analytics capture, keyed on the DB transition.
                await self._track_workflow_event(
                    "task_run_failed",
                    {
                        "run_id": run_id,
                        "task_id": self.context.task_id,
                        "repository": self.context.repository,
                        "origin_product": self.context.origin_product,
                        "environment": self.context.environment,
                        "mode": self.context.mode,
                        "run_source": self.context.run_source,
                        "runtime_adapter": self.context.runtime_adapter,
                        "provider": self.context.provider,
                        "model": self.context.model,
                        "reasoning_effort": self.context.reasoning_effort,
                        "error_type": type(e).__name__,
                        "error_message": truncate_error_message(str(e)),
                        "sandbox_id": current_sandbox_id,
                        **activity_error,
                    },
                    capture_analytics=False,
                )
            await self._update_task_run_status(
                "failed",
                error_message=error_message,
                run_id=run_id,
                error_type=error_type,
                failed_activity_type=activity_error.get("temporal_activity_type"),
                failed_activity_retry_state=activity_error.get("temporal_activity_retry_state"),
            )
            if self._context:
                await self._post_slack_update()

            return ProcessTaskOutput(
                success=False,
                task_result=None,
                error=error_message,
                sandbox_id=current_sandbox_id,
            )

        finally:
            # Skip teardown on a continue_as_new hand-off (a `return` here would swallow the
            # ContinueAsNewError); the loops are already stopped and the sandbox lives on.
            if not continuing_as_new:
                try:
                    await self._stop_egress_observation()
                    if self._active_followup_task is not None:
                        await self._cancel_relay(self._active_followup_task)
                        self._active_followup_task = None
                    if credential_refresh_task is not None:
                        await self._cancel_relay(credential_refresh_task)
                    if preview_task is not None:
                        await self._cancel_relay(preview_task)
                    if agent_shadow_task is not None:
                        await self._cancel_relay(agent_shadow_task)
                    await self._flush_boot_telemetry_tasks()
                    await self._flush_pending_progress_activities()
                    await self._close_dev_stack_preview_progress()

                    cleanup_sandbox_id = sandbox_id or self._sandbox_id_for_cleanup
                    if cleanup_sandbox_id:
                        if self._agent_memory_persist_enabled:
                            await self._persist_agent_memory_at_teardown(cleanup_sandbox_id)
                        if (
                            self._context
                            and self._context.mode == "interactive"
                            and self._context.use_modal_resume_snapshots
                        ):
                            await self._create_resume_snapshot(
                                cleanup_sandbox_id,
                                reason="teardown",
                                allow_pruning=True,
                            )

                        if self._context:
                            await self._read_sandbox_logs(cleanup_sandbox_id)
                        await self._cleanup_sandbox(
                            cleanup_sandbox_id,
                            complete_stream=True,
                        )
                        sandbox_cleaned = True
                        self._sandbox_id_for_cleanup = None
                    elif not run_stream_completed and (self._context is None or self._context.environment == "cloud"):
                        await self._complete_run_stream(run_id)
                    if self._agent_memory_persist_task is not None:
                        await self._cancel_relay(self._agent_memory_persist_task)

                    if sandbox_cleaned and self._slack_thread_context and self._context:
                        await self._post_slack_update(sandbox_cleaned=True)
                finally:
                    if (
                        self._context
                        and self.context.origin_product in {_ORIGIN_PRODUCT_SIGNAL_REPORT, "signals_scout"}
                        and (self.context.state or {}).get("billing_product") != "posthog_ai"
                        and workflow.patched("signals-publish-spend-on-completion")
                    ):
                        try:
                            await workflow.execute_activity(
                                complete_signal_spend,
                                run_id,
                                start_to_close_timeout=timedelta(minutes=15),
                                schedule_to_close_timeout=timedelta(minutes=15),
                                retry_policy=RetryPolicy(
                                    initial_interval=timedelta(seconds=5), maximum_interval=timedelta(seconds=30)
                                ),
                            )
                        except temporalio.exceptions.ActivityError:
                            workflow.logger.exception(
                                "signals.spend.accounting_failed", extra={"run_id": run_id, "stage": "task_completion"}
                            )

    async def _provision_and_start_agent(self, input: ProcessTaskInput, run_id: str) -> tuple[str, str, str | None]:
        """Initial-run setup: resolve agent-design, provision the sandbox, start the agent
        server. Returns (sandbox_id, sandbox_url, connect_token). Skipped on continue_as_new."""
        if workflow.patched(_PATCH_ID_BACKGROUND_SLACK_AND_TRACK):
            sandbox_output = await self._get_sandbox_alongside_pre_provision_steps(run_id)
        else:
            await self._run_pre_provision_steps(run_id)
            sandbox_output = await self._get_sandbox_for_repository()
        sandbox_id = sandbox_output.sandbox_id
        self._boot_path = sandbox_output.boot_path
        self._image_source = sandbox_output.image_source

        # TODO(tasks): Re-enable snapshot creation
        # if sandbox_output.should_create_snapshot and self.context.repository and self.context.github_integration_id:
        #     await self._trigger_snapshot_workflow()

        # Run the PostHog setup wizard before the agent, when this is a cloud wizard run.
        # The wizard integrates PostHog and dirties the working tree; the agent then commits
        # those changes, opens the PR, and keeps it green (it never implements PostHog itself).
        wizard_ms = await self._run_wizard_if_configured(sandbox_output)

        # Start agent-server for direct connection from PostHog Desktop
        if sandbox_output.agent_server_launched:
            agent_server_output = await self._await_agent_server_ready(sandbox_output, boot_excluded_ms=wizard_ms)
        else:
            await self._emit_progress("agent", "in_progress", "Starting agent", "setup", wait=False)
            agent_server_output = await self._start_agent_server(sandbox_output, boot_excluded_ms=wizard_ms)
        self._agent_shadow_launched = bool(sandbox_output.agent_shadow_launched or agent_server_output.shadow_launched)
        self._agent_ready_at = workflow.now() if self._agent_boot_interaction_telemetry_enabled else None
        self._flush_boot_milestones_before_ready()
        await self._emit_progress("agent", "completed", "Agent ready", "setup", wait=False)

        await self._track_workflow_event(
            "sandbox_started",
            {
                "run_id": run_id,
                "task_run_id": run_id,
                "task_id": self.context.task_id,
                "team_id": self.context.team_id,
                "origin_product": self.context.origin_product,
                "sandbox_id": sandbox_id,
                "sandbox_url": agent_server_output.sandbox_url,
                "used_snapshot": sandbox_output.used_snapshot,
                "repository": self.context.repository,
                "boot_path": sandbox_output.boot_path,
                "image_source": sandbox_output.image_source,
                "custom_image_id": None
                if (self.context.state or {}).get("custom_image_fallback_reason")
                or sandbox_output.custom_image_fallback_reason
                else (self.context.state or {}).get("custom_image_id"),
                "boot_total_ms": agent_server_output.boot_total_ms,
                "sandbox_create_ms": sandbox_output.create_ms,
                "repo_clone_ms": sandbox_output.clone_ms,
                "branch_checkout_ms": sandbox_output.checkout_ms,
                "agent_launch_ms": sandbox_output.launch_ms,
                "agent_prepare_ms": (
                    agent_server_output.prepare_ms
                    if agent_server_output.prepare_ms is not None
                    else sandbox_output.agent_prepare_ms
                ),
                "agent_invoke_ms": (
                    agent_server_output.invoke_ms
                    if agent_server_output.invoke_ms is not None
                    else sandbox_output.agent_invoke_ms
                ),
                "agent_health_poll_ms": agent_server_output.health_poll_ms,
                "agent_ready_wait_ms": agent_server_output.ready_wait_ms,
                "agent_session_init_ms": agent_server_output.session_init_ms,
                "agent_server_total_ms": agent_server_output.boot_phases_ms.get("server_total"),
                "agent_server_process_total_ms": agent_server_output.boot_phases_ms.get("process_total"),
                "agent_server_http_ready_ms": agent_server_output.boot_phases_ms.get("http_ready"),
                "agent_launcher_to_process_ms": agent_server_output.boot_phases_ms.get("launcher_to_process"),
                "agent_context_fetch_ms": agent_server_output.boot_phases_ms.get("context_fetch"),
                "agent_acp_initialize_ms": agent_server_output.boot_phases_ms.get("acp_initialize"),
                "agent_repository_ready_ms": agent_server_output.boot_phases_ms.get("repository_ready"),
                "agent_session_dependencies_ms": agent_server_output.boot_phases_ms.get("session_dependencies"),
                "agent_session_create_ms": agent_server_output.boot_phases_ms.get("session_create"),
                "agent_shadow_launched": self._agent_shadow_launched,
            },
        )
        return sandbox_id, agent_server_output.sandbox_url, agent_server_output.connect_token

    async def _run_pre_provision_steps(self, run_id: str) -> None:
        if self._slack_thread_context:
            self._is_agent_design_enabled = await self._resolve_agent_design_flag()
        await self._update_task_run_status("in_progress")

        # Announce the first progress step immediately so the desktop card
        # shows up before any provisioning log lines arrive.
        sandbox_label = self._sandbox_setup_label()
        await self._emit_progress("sandbox", "in_progress", sandbox_label, "setup", wait=False)

        await self._track_workflow_event("task_run_started", self._task_run_started_properties(run_id))

        # Agent-design path owns this surface via per-turn relay children.
        if not self._is_agent_design_enabled:
            await self._post_slack_update()
        elif self._slack_thread_context:
            # The first turn's relay starts now, so the plan shows while the sandbox provisions.
            await self._start_slack_agent_design_relay(
                self._slack_thread_context, setup_title=sandbox_label, person_message=self._opening_person_message
            )
            self._early_slack_relay_open = True

    async def _get_sandbox_alongside_pre_provision_steps(self, run_id: str) -> GetSandboxForRepositoryOutput:
        if self._slack_thread_context:
            self._is_agent_design_enabled = await self._resolve_agent_design_flag()
        await self._update_task_run_status("in_progress")
        sandbox_label = self._sandbox_setup_label()
        await self._emit_progress("sandbox", "in_progress", sandbox_label, "setup", wait=False)
        announce = asyncio.create_task(self._announce_run_started(sandbox_label))
        if self._is_agent_design_enabled:
            self._slack_setup_chain = announce
            self._early_slack_relay_open = True
        track = asyncio.create_task(
            self._track_workflow_event("task_run_started", self._task_run_started_properties(run_id))
        )
        try:
            sandbox_output = await self._get_sandbox_for_repository()
        except asyncio.CancelledError:
            announce.cancel()
            track.cancel()
            await asyncio.gather(announce, track, return_exceptions=True)
            raise
        except Exception:
            await asyncio.gather(announce, track, return_exceptions=True)
            raise
        await asyncio.gather(announce, track)
        return sandbox_output

    async def _announce_run_started(self, sandbox_label: str) -> None:
        if not self._is_agent_design_enabled:
            await self._post_slack_update()
        elif self._slack_thread_context:
            await self._start_slack_agent_design_relay(
                self._slack_thread_context, setup_title=sandbox_label, person_message=self._opening_person_message
            )

    def _sandbox_setup_label(self) -> str:
        return "Restoring sandbox" if self.context.is_snapshot_resume else "Setting up sandbox"

    def _task_run_started_properties(self, run_id: str) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "task_id": self.context.task_id,
            "repository": self.context.repository,
            "team_id": self.context.team_id,
        }

    async def _collect_agent_shadow_result(self, sandbox_id: str) -> None:
        try:
            observation = await workflow.execute_activity(
                collect_agent_shadow_result,
                CollectAgentShadowResultInput(sandbox_id=sandbox_id, run_id=self.context.run_id),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            await self._track_workflow_event(
                "agent_shadow_observed",
                {
                    "run_id": self.context.run_id,
                    "task_id": self.context.task_id,
                    "sandbox_id": sandbox_id,
                    "launched": observation.get("launched"),
                    "outcome": observation.get("outcome"),
                    "observed_ready_ms": observation.get("observed_ready_ms"),
                    "production_ready_ms": observation.get("production_ready_ms"),
                    "failure_class": observation.get("failure_class"),
                    "read_timed_out": observation.get("timed_out"),
                },
            )
        except Exception as error:
            workflow.logger.warning(
                "agent_shadow_collection_failed",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id, "error": str(error)},
            )

    def _should_continue_as_new(self, sandbox_id: str | None) -> bool:
        # Only from a clean idle point — no queued work and no live Slack relay child (which
        # is cancelled on parent close). Gated on the start-captured flag so in-flight runs
        # (decoding it to False) and the trigger stay deterministic across replay.
        if self._context is None or not self.context.continue_as_new_enabled or sandbox_id is None:
            return False
        if self._task_completed or self._sandbox_gone:
            return False
        if (
            self._pending_followup is not None
            or self._pending_followups
            or self._heartbeat_received
            or self._client_activity_received
            or self._current_slack_relay_workflow_id is not None
        ):
            return False
        threshold = self.context.continue_as_new_history_threshold
        if threshold and workflow.info().get_current_history_length() >= threshold:
            return True
        return workflow.info().is_continue_as_new_suggested()

    def _build_resumed_input(self, input: ProcessTaskInput, sandbox_id: str) -> ProcessTaskInput:
        return ProcessTaskInput(
            run_id=input.run_id,
            create_pr=input.create_pr,
            slack_thread_context=self._slack_thread_context,
            posthog_mcp_scopes=self._posthog_mcp_scopes,
            prewarmed=False,
            resumed_sandbox=ResumedSandboxState(
                sandbox_id=sandbox_id,
                sandbox_url=self._sandbox_url or "",
                connect_token=self._sandbox_connect_token,
                jwt_kid=self._sandbox_jwt_kid,
                stream_generation=self.context.stream_generation,
                ci_repetitions=self._ci_repetitions,
                ci_idle_skips=self._ci_idle_skips,
                pr_fingerprint=self._pr_fingerprint,
                pr_unresolved_threads=self._pr_unresolved_threads,
                babysit_journal=self._babysit_journal,
                pr_progress_emitted=self._pr_progress_emitted,
                ci_resume_snapshot_created=self._ci_resume_snapshot_created,
                first_user_message_received=self._first_user_message_received,
                is_agent_design_enabled=self._is_agent_design_enabled,
                dev_stack_preview_enabled=self._dev_stack_preview_enabled,
                last_active_time=self._last_active_time.isoformat() if self._last_active_time else None,
                accepted_message_ids=self._accepted_message_ids,
                chain_started_at=self._chain_start_time().isoformat(),
                agent_active=self._agent_active,
                end_of_turn_received=self._end_of_turn_received,
                last_turn_succeeded=self._last_turn_succeeded,
                last_agent_heartbeat_at=(
                    self._last_agent_heartbeat_at.isoformat() if self._last_agent_heartbeat_at else None
                ),
                sandbox_ttl_expires_at=(
                    self._sandbox_ttl_expires_at.isoformat() if self._sandbox_ttl_expires_at else None
                ),
                sandbox_ttl_snapshot_taken=self._sandbox_ttl_snapshot_taken,
                sandbox_ttl_snapshot_saved=self._sandbox_ttl_snapshot_saved,
                sandbox_rotation_idle=self._sandbox_rotation_idle,
                first_command_dispatched_recorded=self._first_command_dispatched_recorded,
                first_agent_activity_recorded=self._first_agent_activity_recorded,
                boot_path=self._boot_path,
                image_source=self._image_source,
                agent_ready_at=self._agent_ready_at.isoformat() if self._agent_ready_at else None,
                agent_boot_interaction_telemetry_enabled=self._agent_boot_interaction_telemetry_enabled,
                startup_worker_started_at=(
                    self._startup_worker_started_at.isoformat() if self._startup_worker_started_at else None
                ),
                startup_context_loaded_at=(
                    self._startup_context_loaded_at.isoformat() if self._startup_context_loaded_at else None
                ),
                sandbox_backend=self.context.sandbox_backend,
                agent_memory_persist_enabled=self._agent_memory_persist_enabled,
                agent_memory_last_actor_user_id=self._agent_memory_last_actor_user_id,
                agent_egress_maintain_for_run=self.context.agent_egress_maintain_for_run,
            ),
        )

    def _chain_start_time(self) -> datetime:
        """Start of the continue_as_new chain, falling back to this run's start time.

        `workflow.info().start_time` is per-run, so a continuation would otherwise restart
        the wall-clock cap from zero, and continuations are triggered by history growth,
        which heartbeats drive.
        """
        return self._chain_started_at or workflow.info().start_time

    def _restore_resumed_state(self, resumed: ResumedSandboxState) -> None:
        self._agent_memory_last_actor_user_id = resumed.agent_memory_last_actor_user_id
        self._sandbox_rotation_idle = resumed.sandbox_rotation_idle
        self._chain_started_at = datetime.fromisoformat(resumed.chain_started_at) if resumed.chain_started_at else None
        self._is_agent_design_enabled = resumed.is_agent_design_enabled
        self._dev_stack_preview_enabled = resumed.dev_stack_preview_enabled
        self._ci_repetitions = resumed.ci_repetitions
        self._ci_idle_skips = resumed.ci_idle_skips
        self._pr_fingerprint = resumed.pr_fingerprint
        self._pr_unresolved_threads = resumed.pr_unresolved_threads
        self._babysit_journal = resumed.babysit_journal
        self._pr_progress_emitted = resumed.pr_progress_emitted
        self._ci_resume_snapshot_created = resumed.ci_resume_snapshot_created
        self._first_user_message_received = resumed.first_user_message_received
        self._accepted_message_ids = resumed.accepted_message_ids
        self._accepted_message_id_set = set(resumed.accepted_message_ids)
        self._last_active_time = datetime.fromisoformat(resumed.last_active_time) if resumed.last_active_time else None
        self._agent_active = resumed.agent_active
        self._end_of_turn_received = resumed.end_of_turn_received
        self._last_turn_succeeded = resumed.last_turn_succeeded
        self._last_agent_heartbeat_at = (
            datetime.fromisoformat(resumed.last_agent_heartbeat_at) if resumed.last_agent_heartbeat_at else None
        )
        self._sandbox_ttl_expires_at = (
            datetime.fromisoformat(resumed.sandbox_ttl_expires_at) if resumed.sandbox_ttl_expires_at else None
        )
        self._sandbox_ttl_snapshot_taken = resumed.sandbox_ttl_snapshot_taken
        self._sandbox_ttl_snapshot_saved = resumed.sandbox_ttl_snapshot_saved
        self._first_command_dispatched_recorded = resumed.first_command_dispatched_recorded
        self._first_agent_activity_recorded = resumed.first_agent_activity_recorded
        self._boot_path = resumed.boot_path
        self._image_source = resumed.image_source
        self._agent_ready_at = datetime.fromisoformat(resumed.agent_ready_at) if resumed.agent_ready_at else None
        self._agent_boot_interaction_telemetry_enabled = resumed.agent_boot_interaction_telemetry_enabled is True
        self._startup_worker_started_at = (
            datetime.fromisoformat(resumed.startup_worker_started_at) if resumed.startup_worker_started_at else None
        )
        self._startup_context_loaded_at = (
            datetime.fromisoformat(resumed.startup_context_loaded_at) if resumed.startup_context_loaded_at else None
        )

    async def _get_task_processing_context(self, input: ProcessTaskInput) -> TaskProcessingContext:
        self._git_egress_supported = workflow.patched("tasks-agent-egress-git-reads")
        context = await workflow.execute_activity(
            get_task_processing_context,
            GetTaskProcessingContextInput(
                run_id=input.run_id,
                create_pr=input.create_pr,
                resumed_sandbox_id=input.resumed_sandbox.sandbox_id if input.resumed_sandbox else None,
                resumed_sandbox_backend=input.resumed_sandbox.sandbox_backend if input.resumed_sandbox else None,
                stream_generation=self._stream_generation,
                launches_agent=True,
                supports_agent_egress_git_reads=self._git_egress_supported,
                resume_agent_egress_enrollment=bool(
                    input.resumed_sandbox
                    and input.resumed_sandbox.agent_egress_maintain_for_run
                    and workflow.patched("agent-egress-enrollment-handoff")
                ),
            ),
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return context

    async def _await_egress_grant(
        self, activity_fn: Callable[[AgentEgressProbeInput], Awaitable[None]], sandbox_id: str
    ) -> None:
        await workflow.execute_activity(
            activity_fn,
            AgentEgressProbeInput(
                config_path=self.context.agent_egress_observation_config or "",
                team_id=self.context.team_id,
                run_id=self.context.run_id,
                sandbox_id=sandbox_id,
                enrollment=True,
            ),
            start_to_close_timeout=timedelta(seconds=10),
            schedule_to_close_timeout=timedelta(minutes=6),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_interval=timedelta(seconds=5),
                non_retryable_error_types=["ValueError"],
            ),
        )

    async def _get_sandbox_for_repository(self) -> GetSandboxForRepositoryOutput:
        prepared = await workflow.execute_activity(
            prepare_sandbox_for_repository,
            PrepareSandboxForRepositoryInput(context=self.context),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=len(GITHUB_TOKEN_RETRY_DELAYS_SECONDS) + 1),
        )

        created = await self._run_sandbox_creation_activity(prepared)
        self._sandbox_id_for_cleanup = created.sandbox_id
        self._sandbox_jwt_kid = created.jwt_kid
        self._dev_stack_preview_enabled = self._dev_stack_preview_enabled and created.dev_stack_preview_sized
        self._record_sandbox_deadline(created)
        if self._task_completed and prepared.sandbox_creation_cancellable:
            raise _TaskCompletedDuringSandboxCreation
        used_snapshot = created.used_snapshot if created.used_snapshot is not None else prepared.used_snapshot
        if used_snapshot:
            await self._emit_progress(
                "sandbox",
                "completed",
                "Restored sandbox",
                "setup",
                detail="Resumed from a previous snapshot",
                wait=False,
            )
        else:
            await self._emit_progress("sandbox", "completed", "Sandbox ready", "setup", wait=False)

        # Resuming from a filesystem snapshot carries the previous run's
        # credentials baked into .git/config and any agentsh env file — refresh
        # them before any sandbox command (diagnostics, fetch, checkout) runs.
        if used_snapshot and prepared.snapshot_external_id:
            try:
                await workflow.execute_activity(
                    inject_fresh_tokens_on_resume,
                    InjectFreshTokensOnResumeInput(
                        context=self.context,
                        sandbox_id=created.sandbox_id,
                        repository=prepared.repository,
                    ),
                    start_to_close_timeout=timedelta(minutes=2),
                    # A dead sandbox or unsafe restored filesystem needs a fresh sandbox.
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        non_retryable_error_types=list(RESUME_SNAPSHOT_INVALID_ERROR_TYPES),
                    ),
                )
            except Exception as e:
                # A dead sandbox or unsafe restored filesystem falls back: drop the poison snapshot, discard the
                # sandbox, and provision fresh (the agent resumes from run-log history, not the
                # filesystem). Anything else — e.g. credential failures — would hit a fresh
                # sandbox too, so let it fail the run without trashing a valid snapshot.
                if not _is_dead_sandbox_failure(e):
                    raise
                workflow.logger.warning(
                    "resume_restore_failed_falling_back_to_fresh_sandbox",
                    extra={
                        "run_id": self.context.run_id,
                        "sandbox_id": created.sandbox_id,
                        "snapshot_external_id": prepared.snapshot_external_id,
                        "error": str(e),
                        **self._activity_error_properties(e),
                    },
                )
                await workflow.execute_activity(
                    invalidate_resume_snapshot,
                    InvalidateResumeSnapshotInput(
                        run_id=self.context.run_id,
                        snapshot_external_id=prepared.snapshot_external_id,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                self._resume_snapshot_invalidated = True
                await self._cleanup_sandbox(created.sandbox_id)
                self._sandbox_id_for_cleanup = None
                fresh_image_source, fresh_image_source_label = get_fresh_image_source_for_context(self.context)
                prepared = replace(
                    prepared,
                    snapshot_id=None,
                    snapshot_external_id=None,
                    used_snapshot=False,
                    should_create_snapshot=True,
                    snapshot_mount_path=None,
                    snapshot_source="none",
                    image_source=fresh_image_source,
                    image_source_label=fresh_image_source_label,
                )
                await self._emit_progress(
                    "sandbox",
                    "in_progress",
                    "Setting up sandbox",
                    "setup",
                    detail="Previous session could not be restored; starting fresh",
                    wait=False,
                )
                created = await self._run_sandbox_creation_activity(prepared)
                self._sandbox_id_for_cleanup = created.sandbox_id
                self._sandbox_jwt_kid = created.jwt_kid
                self._dev_stack_preview_enabled = self._dev_stack_preview_enabled and created.dev_stack_preview_sized
                self._record_sandbox_deadline(created)
                if self._task_completed and prepared.sandbox_creation_cancellable:
                    raise _TaskCompletedDuringSandboxCreation
                used_snapshot = False
                await self._emit_progress("sandbox", "completed", "Sandbox ready", "setup", wait=False)

        if self._git_egress_required():
            if used_snapshot:
                raise ValueError("Git egress requires a fresh sandbox")
            self._agent_egress_observation_task = asyncio.create_task(self._observe_egress(created.sandbox_id))
            await self._await_egress_grant(await_agent_egress_git, created.sandbox_id)

        if (
            self.context.agent_egress_enrollment_enabled
            and self.context.github_api_read_access_requested
            and workflow.patched("agent-egress-independent-api-readiness")
        ):
            if used_snapshot:
                raise ValueError("GitHub API egress requires a fresh sandbox")
            if self._agent_egress_observation_task is None:
                self._agent_egress_observation_task = asyncio.create_task(self._observe_egress(created.sandbox_id))
            await self._await_egress_grant(await_agent_egress_github_api, created.sandbox_id)

        if self.context.agent_egress_github_api_reads and workflow.patched("agent-egress-github-api-helper-readiness"):
            await self._await_egress_grant(await_agent_egress_github_api_helper, created.sandbox_id)

        can_clone_without_integration = is_public_sandbox_repo(prepared.repository)
        has_clone_credentials = (
            self.context.has_github_credentials
            or self._git_egress_required()
            or can_clone_without_integration
            or (self.context.has_gitlab_credentials and workflow.patched("tasks-gitlab-clone-2026-11"))
        )

        repositories_to_clone = [] if used_snapshot or not has_clone_credentials else self.context.repositories
        will_clone = bool(repositories_to_clone)
        checkout_repository = self.context.repositories[0] if len(self.context.repositories) == 1 else None
        will_checkout = bool(checkout_repository and prepared.branch and has_clone_credentials)

        overlap = bool(self.context.overlap_clone_boot_enabled and will_clone)
        boot_path = "overlap" if overlap else "classic"
        launch_ms: int | None = None
        agent_prepare_ms: int | None = None
        agent_invoke_ms: int | None = None
        if overlap:
            await self._emit_progress("agent", "in_progress", "Starting agent", "setup", wait=False)
            launch_output = await self._launch_agent_server(created, defer_for_clone=True, used_snapshot=used_snapshot)
            launch_ms = launch_output.launch_ms if launch_output else None
            agent_prepare_ms = launch_output.prepare_ms if launch_output else None
            agent_invoke_ms = launch_output.invoke_ms if launch_output else None
            self._agent_shadow_launched = bool(launch_output and launch_output.shadow_launched)

        clone_ms: int | None = None
        failed_repositories: set[str] = set()
        materialized_failed_repositories: set[str] = set()
        repo_ready_released = False
        release_after_primary_clone = overlap and len(repositories_to_clone) > 1
        if will_clone:
            await self._emit_progress("clone", "in_progress", "Cloning repository", "setup", wait=False)
            fail_on_primary_clone_failure = workflow.patched(_PATCH_ID_FAIL_RUN_ON_PRIMARY_CLONE_FAILURE)

            async def clone_repository(
                repository: str,
            ) -> tuple[CloneRepositoryInSandboxOutput | None, bool, bool]:
                try:
                    clone_output = await workflow.execute_activity(
                        clone_repository_in_sandbox,
                        CloneRepositoryInSandboxInput(
                            context=self.context,
                            sandbox_id=created.sandbox_id,
                            repository=repository,
                            github_token=prepared.github_token,
                            shallow_clone=prepared.shallow_clone,
                            gitlab_token=prepared.gitlab_token,
                        ),
                        start_to_close_timeout=timedelta(minutes=5),
                        schedule_to_close_timeout=timedelta(minutes=5),
                        retry_policy=RetryPolicy(maximum_attempts=len(REPOSITORY_CLONE_RETRY_DELAYS_SECONDS) + 1),
                    )
                except Exception as error:
                    if _is_dead_sandbox_failure(error):
                        raise
                    if fail_on_primary_clone_failure and repository == repositories_to_clone[0]:
                        raise
                    workflow.logger.warning(
                        "repository_clone_failed_continuing_without_repository",
                        extra={
                            "run_id": self.context.run_id,
                            "sandbox_id": created.sandbox_id,
                            "repository": repository,
                            "error": str(error),
                        },
                    )
                    clone_output = None
                    clone_failed = True
                else:
                    clone_failed = False

                is_primary_repository = repository == repositories_to_clone[0]
                should_release_after_clone = release_after_primary_clone and is_primary_repository
                should_materialize_failure = release_after_primary_clone and clone_failed
                if should_release_after_clone or should_materialize_failure:
                    await self._mark_repo_ready(
                        created.sandbox_id,
                        failed_repositories=[repository] if clone_failed else None,
                        release_barrier=should_release_after_clone,
                    )
                return clone_output, clone_failed, should_release_after_clone

            clone_outputs = []
            if workflow.patched(_PATCH_ID_GIT_EGRESS_CLONE_CONCURRENCY) and self._git_egress_required():
                # Start clones in waves capped at the proxy's per-execution Git transfer
                # limit; direct clones keep starting together.
                clone_limit = min(len(repositories_to_clone), GIT_EGRESS_CLONE_CONCURRENCY)
                for start in range(0, len(repositories_to_clone), clone_limit):
                    clone_outputs.extend(
                        await asyncio.gather(
                            *(
                                clone_repository(repository)
                                for repository in repositories_to_clone[start : start + clone_limit]
                            )
                        )
                    )
            else:
                clone_outputs = await asyncio.gather(
                    *(clone_repository(repository) for repository in repositories_to_clone)
                )
            clone_durations: list[int] = []
            for repository, (clone_output, clone_failed, released_after_clone) in zip(
                repositories_to_clone, clone_outputs
            ):
                if clone_failed:
                    failed_repositories.add(repository)
                    if release_after_primary_clone:
                        materialized_failed_repositories.add(repository)
                repo_ready_released = repo_ready_released or released_after_clone
                if (duration := getattr(clone_output, "clone_ms", None)) is not None:
                    clone_durations.append(duration)
            clone_ms = sum(clone_durations) if clone_durations else None
            if failed_repositories:
                failed_list = ", ".join(sorted(failed_repositories))
                remaining_failed_repositories = sorted(failed_repositories - materialized_failed_repositories)
                should_release_barrier = overlap and not repo_ready_released
                if remaining_failed_repositories or should_release_barrier:
                    await self._mark_repo_ready(
                        created.sandbox_id,
                        failed_repositories=remaining_failed_repositories or None,
                        release_barrier=should_release_barrier,
                    )
                    repo_ready_released = repo_ready_released or should_release_barrier
                await self._emit_progress(
                    "clone",
                    "completed",
                    "Repository clone failed; continuing without it",
                    "setup",
                    detail=f"Could not clone: {failed_list}",
                    wait=False,
                )
            else:
                clone_label = "Cloned repository" if len(repositories_to_clone) == 1 else "Cloned repositories"
                await self._emit_progress("clone", "completed", clone_label, "setup", wait=False)

        state = self.context.state or {}
        is_resume = bool(state.get("resume_from_run_id") or is_same_run_resume_state(state))
        workspace_restored = is_resume and (
            bool(used_snapshot and prepared.snapshot_external_id)
            or not workflow.patched(_PATCH_ID_CHECKOUT_BRANCH_ON_UNRESTORED_RESUME)
        )
        checkout_ms: int | None = None
        if will_checkout and checkout_repository not in failed_repositories and not workspace_restored:
            assert checkout_repository is not None
            assert prepared.branch is not None
            branch_label_active = f"Checking out branch {prepared.branch}"
            branch_label_done = f"Checked out branch {prepared.branch}"
            await self._emit_progress("checkout", "in_progress", branch_label_active, "setup", wait=False)
            checkout_output = await workflow.execute_activity(
                checkout_branch_in_sandbox,
                CheckoutBranchInSandboxInput(
                    context=self.context,
                    sandbox_id=created.sandbox_id,
                    repository=checkout_repository,
                    branch=prepared.branch,
                    github_token=prepared.github_token,
                    shallow_clone=prepared.shallow_clone,
                    used_snapshot=used_snapshot,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            # Pre-rollout histories (and mocked tests) recorded a null result here.
            checkout_ms = getattr(checkout_output, "checkout_ms", None)
            await self._emit_progress("checkout", "completed", branch_label_done, "setup", wait=False)

        # Gated on recorded activity output, not workflow.patched: the env var only
        # exists in histories written after the context layer shipped, so replays of
        # pre-rollout histories skip this command deterministically.
        if prepared.environment_variables.get("POSTHOG_CONTEXT_LAYER_PATH"):
            await workflow.execute_activity(
                materialize_context_layer_in_sandbox,
                MaterializeContextLayerInput(context=self.context, sandbox_id=created.sandbox_id),
                start_to_close_timeout=timedelta(minutes=3),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )

        if overlap and not repo_ready_released:
            await self._mark_repo_ready(created.sandbox_id)

        return GetSandboxForRepositoryOutput(
            sandbox_id=created.sandbox_id,
            sandbox_url=created.sandbox_url,
            connect_token=created.connect_token,
            used_snapshot=used_snapshot,
            should_create_snapshot=not used_snapshot,
            jwt_kid=created.jwt_kid,
            agent_server_launched=overlap,
            boot_path=boot_path,
            image_source=prepared.image_source,
            create_ms=created.create_ms,
            clone_ms=clone_ms,
            checkout_ms=checkout_ms,
            launch_ms=launch_ms,
            agent_prepare_ms=agent_prepare_ms,
            agent_invoke_ms=agent_invoke_ms,
            dev_stack_preview_sized=created.dev_stack_preview_sized,
            agent_shadow_launched=self._agent_shadow_launched,
            custom_image_fallback_reason=created.custom_image_fallback_reason,
        )

    async def _run_sandbox_creation_activity(
        self, prepared: PrepareSandboxForRepositoryOutput
    ) -> CreateSandboxForRepositoryOutput:
        activity_input = CreateSandboxForRepositoryInput(context=self.context, prepared=prepared)
        creation_timeout = timedelta(seconds=prepared.sandbox_creation_timeout_seconds)
        retry_policy = RetryPolicy(maximum_attempts=3)
        if not prepared.sandbox_creation_cancellable:
            return await workflow.execute_activity(
                create_sandbox_for_repository,
                activity_input,
                start_to_close_timeout=creation_timeout,
                retry_policy=retry_policy,
            )

        creation = workflow.start_activity(
            create_sandbox_for_repository,
            activity_input,
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            heartbeat_timeout=timedelta(seconds=30),
            start_to_close_timeout=creation_timeout,
            retry_policy=retry_policy,
        )
        completion = asyncio.create_task(workflow.wait_condition(lambda: self._task_completed))
        done, _ = await asyncio.wait({creation, completion}, return_when=asyncio.FIRST_COMPLETED)
        if creation in done:
            completion.cancel()
            try:
                await completion
            except asyncio.CancelledError:
                pass
            return await creation

        creation.cancel()
        try:
            await creation
        except (asyncio.CancelledError, temporalio.exceptions.ActivityError):
            pass
        raise _TaskCompletedDuringSandboxCreation

    async def _cleanup_sandbox(self, sandbox_id: str, *, complete_stream: bool = False) -> None:
        await self._stop_egress_observation()
        context = self._context
        run_id = context.run_id if context else self._run_id_for_cleanup
        cleanup_input = CleanupSandboxInput(
            sandbox_id=sandbox_id,
            run_id=run_id,
            complete_stream_on_cleanup=bool(run_id and complete_stream),
            stream_generation=context.stream_generation if context else self._stream_generation,
        )
        try:
            await workflow.execute_activity(
                cleanup_sandbox,
                cleanup_input,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except Exception:
            if run_id and complete_stream:
                await self._complete_run_stream(run_id)
            raise

    async def _complete_run_stream(self, run_id: str) -> None:
        await workflow.execute_activity(
            complete_run_stream,
            CompleteRunStreamInput(
                run_id=run_id,
                stream_generation=self._context.stream_generation if self._context else self._stream_generation,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _read_sandbox_logs(self, sandbox_id: str) -> None:
        try:
            logs = await workflow.execute_activity(
                read_sandbox_logs,
                ReadSandboxLogsInput(sandbox_id=sandbox_id, run_id=self.context.run_id),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            if logs:
                workflow.logger.info(f"Agent-server logs from sandbox {sandbox_id}:\n{logs}")
        except Exception as e:
            workflow.logger.warning(f"Failed to read sandbox logs: {e}")

    async def _run_wizard_if_configured(self, sandbox_output: GetSandboxForRepositoryOutput) -> int:
        """Run the setup wizard in the sandbox before the agent, for cloud wizard runs only.

        Fails the run on a non-zero wizard exit (maximum_attempts=1, and the wizard is non-idempotent
        once it has modified files), rather than handing a half-integrated tree to the agent.
        """
        repository = self.context.repository
        # `is not None` (not truthiness): an empty config dict still means "this is a wizard run".
        if self.context.wizard_config is None or not repository:
            return 0

        await self._emit_progress("wizard", "in_progress", "Running PostHog setup wizard", "setup", wait=False)
        started_at = workflow.now()
        await workflow.execute_activity(
            run_wizard,
            RunWizardInput(
                context=self.context,
                sandbox_id=sandbox_output.sandbox_id,
                repository=repository,
            ),
            # Above WIZARD_RUN_TIMEOUT_SECONDS (45 min) so the wizard's own timeout bounds the run;
            # the headroom covers the sandbox lookup and writing the output log.
            start_to_close_timeout=timedelta(minutes=50),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        wizard_ms = int((workflow.now() - started_at).total_seconds() * 1000)
        await self._emit_progress("wizard", "completed", "Ran PostHog setup wizard", "setup", wait=False)
        return wizard_ms

    @staticmethod
    def _workflow_start_at_iso() -> str | None:
        """Workflow start time for the boot-total metric; None outside a workflow event loop (unit tests)."""
        try:
            return workflow.info().start_time.isoformat()
        except Exception:
            return None

    async def _start_agent_server(
        self, sandbox_output: GetSandboxForRepositoryOutput, *, boot_excluded_ms: int = 0
    ) -> StartAgentServerOutput:
        return await workflow.execute_activity(
            start_agent_server,
            StartAgentServerInput(
                context=self.context,
                sandbox_id=sandbox_output.sandbox_id,
                sandbox_url=sandbox_output.sandbox_url,
                sandbox_connect_token=sandbox_output.connect_token,
                posthog_mcp_scopes=self._posthog_mcp_scopes,
                boot_path=sandbox_output.boot_path,
                used_snapshot=sandbox_output.used_snapshot,
                workflow_start_at=self._workflow_start_at_iso(),
                boot_excluded_ms=boot_excluded_ms,
            ),
            start_to_close_timeout=timedelta(minutes=15),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _launch_agent_server(
        self, created: CreateSandboxForRepositoryOutput, *, defer_for_clone: bool, used_snapshot: bool | None = None
    ) -> StartAgentServerOutput:
        return await workflow.execute_activity(
            launch_agent_server,
            StartAgentServerInput(
                context=self.context,
                sandbox_id=created.sandbox_id,
                sandbox_url=created.sandbox_url,
                sandbox_connect_token=created.connect_token,
                posthog_mcp_scopes=self._posthog_mcp_scopes,
                defer_for_clone=defer_for_clone,
                boot_path="overlap",
                used_snapshot=used_snapshot,
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _mark_repo_ready(
        self,
        sandbox_id: str,
        failed_repositories: list[str] | None = None,
        *,
        release_barrier: bool = True,
    ) -> None:
        await workflow.execute_activity(
            mark_repo_ready,
            MarkRepoReadyInput(
                sandbox_id=sandbox_id,
                run_id=self.context.run_id,
                failed_repositories=failed_repositories,
                release_barrier=release_barrier,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _await_agent_server_ready(
        self, sandbox_output: GetSandboxForRepositoryOutput, *, boot_excluded_ms: int = 0
    ) -> StartAgentServerOutput:
        return await workflow.execute_activity(
            await_agent_server_ready,
            StartAgentServerInput(
                context=self.context,
                sandbox_id=sandbox_output.sandbox_id,
                sandbox_url=sandbox_output.sandbox_url,
                sandbox_connect_token=sandbox_output.connect_token,
                posthog_mcp_scopes=self._posthog_mcp_scopes,
                boot_path=sandbox_output.boot_path,
                used_snapshot=sandbox_output.used_snapshot,
                workflow_start_at=self._workflow_start_at_iso(),
                boot_excluded_ms=boot_excluded_ms,
            ),
            start_to_close_timeout=timedelta(minutes=15),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _forward_pending_user_message(self) -> None:
        state = self.context.state or {}
        if self.context.task_runtime == "pi" and (
            state.get("pending_user_message") or state.get("pending_user_artifact_ids")
        ):
            self._record_first_command_dispatched()
        await workflow.execute_activity(
            forward_pending_user_message,
            self.context.run_id,
            start_to_close_timeout=timedelta(seconds=PENDING_MESSAGE_FORWARD_TIMEOUT_SECONDS),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    def _should_forward_pending_user_message(self) -> bool:
        if not self._context:
            return False

        state = self.context.state or {}
        is_resume = bool(state.get("resume_from_run_id") or is_same_run_resume_state(state))
        return self.context.mode != "interactive" and not is_resume

    async def _track_workflow_event(self, event_name: str, properties: dict, capture_analytics: bool = True) -> None:
        track_input = TrackWorkflowEventInput(
            event_name=event_name,
            distinct_id=self.context.distinct_id,
            properties=properties,
            groups={
                "organization": self.context.organization_id,
                "project": self.context.team_uuid,
            },
            capture_analytics=capture_analytics,
        )
        await workflow.execute_activity(
            track_workflow_event,
            track_input,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    def _schedule_boot_milestone(self, event_name: str) -> None:
        now = workflow.now()
        since_agent_ready_ms = (
            max(0, int((now - self._agent_ready_at).total_seconds() * 1000)) if self._agent_ready_at else None
        )
        runtime = sandbox_runtime_label(self.context.use_modal_vm_sandbox)
        properties = {
            "run_id": self.context.run_id,
            "task_id": self.context.task_id,
            "sandbox_id": self._sandbox_id_for_cleanup,
            "elapsed_ms": max(0, int((now - self._chain_start_time()).total_seconds() * 1000)),
            "since_agent_ready_ms": since_agent_ready_ms,
            "boot_path": self._boot_path,
            "runtime": runtime,
            "image_source": self._image_source,
            "origin_product": self.context.origin_product,
            "mode": self.context.mode,
            "task_runtime": self.context.task_runtime,
            "runtime_adapter": self.context.runtime_adapter,
            "provider": self.context.provider,
            "sandbox_backend": self.context.sandbox_backend,
            "transport": "sequenced_ingest" if self.context.sandbox_event_ingest_enabled else "sse",
            "prewarmed": self._prewarmed,
        }
        if self._startup_worker_started_at is not None:
            accepted_at = self._chain_start_time()
            requested_at = self.context.startup_requested_at
            if requested_at is None and not is_same_run_resume_state(self.context.state or {}):
                requested_at = (self.context.state or {}).get("startup_requested_at")
            properties.update(
                {
                    "observed_at": now.isoformat(),
                    "workflow_accepted_at": accepted_at.isoformat(),
                    "worker_started_at": self._startup_worker_started_at.isoformat(),
                    "context_loaded_at": self._startup_context_loaded_at.isoformat()
                    if self._startup_context_loaded_at
                    else None,
                    "startup_requested_at": requested_at,
                    "run_environment": self.context.environment,
                    "agent_ready_at": self._agent_ready_at.isoformat() if self._agent_ready_at else None,
                }
            )
            if isinstance(requested_at, str):
                try:
                    requested = datetime.fromisoformat(requested_at)
                    if requested.tzinfo is not None and requested <= now:
                        properties["since_startup_requested_ms"] = int((now - requested).total_seconds() * 1000)
                        properties["handoff_ms"] = max(0, int((accepted_at - requested).total_seconds() * 1000))
                except ValueError:
                    pass
            properties["worker_wait_ms"] = max(
                0, int((self._startup_worker_started_at - accepted_at).total_seconds() * 1000)
            )
            if self._startup_context_loaded_at is not None:
                properties["task_setup_ms"] = max(
                    0, int((self._startup_context_loaded_at - self._startup_worker_started_at).total_seconds() * 1000)
                )
        if since_agent_ready_ms is not None:
            self._record_boot_milestone_sample(event_name, since_agent_ready_ms)
        else:
            # A non-interactive agent can start its first turn before the readiness
            # activity returns; the sample is taken once readiness is stamped.
            self._boot_milestones_before_ready.append((event_name, now))
        task = asyncio.create_task(self._track_boot_milestone(event_name, properties))
        self._boot_telemetry_tasks.append(task)

    def _record_boot_milestone_sample(self, event_name: str, since_agent_ready_ms: int) -> None:
        record_agent_boot_milestone_ms(
            since_agent_ready_ms,
            milestone=event_name,
            origin_product=self.context.origin_product,
            boot_path=self._boot_path,
            runtime=sandbox_runtime_label(self.context.use_modal_vm_sandbox),
            sandbox_backend=self.context.sandbox_backend,
            runtime_adapter=self.context.runtime_adapter,
            prewarmed=self._prewarmed,
        )

    def _flush_boot_milestones_before_ready(self) -> None:
        if self._agent_ready_at is None:
            return
        for event_name, observed_at in self._boot_milestones_before_ready:
            since_agent_ready_ms = max(0, int((observed_at - self._agent_ready_at).total_seconds() * 1000))
            self._record_boot_milestone_sample(event_name, since_agent_ready_ms)
        self._boot_milestones_before_ready.clear()

    def _record_first_command_dispatched(self) -> None:
        if self._first_command_dispatched_recorded or not self._agent_boot_interaction_telemetry_enabled:
            return
        if self._context is None:
            return
        self._first_command_dispatched_recorded = True
        self._schedule_boot_milestone("agent_first_command_dispatched")

    def _record_first_agent_activity(self) -> None:
        if self._first_agent_activity_recorded or not self._agent_boot_interaction_telemetry_enabled:
            return
        if self._context is None:
            return
        self._first_agent_activity_recorded = True
        self._schedule_boot_milestone("agent_first_activity_observed")

    async def _track_boot_milestone(self, event_name: str, properties: dict[str, Any]) -> None:
        try:
            await self._track_workflow_event(event_name, properties)
        except Exception as error:
            workflow.logger.warning(
                "agent_boot_milestone_tracking_failed",
                extra={"run_id": self.context.run_id, "event_name": event_name, "error": str(error)},
            )

    async def _flush_boot_telemetry_tasks(self) -> None:
        while self._boot_telemetry_tasks:
            pending = [task for task in self._boot_telemetry_tasks if not task.done()]
            self._boot_telemetry_tasks.clear()
            if pending:
                await asyncio.gather(*pending)

    async def _report_sandbox_deadline_outcome(self, *, outcome: str, reason: str | None, duration: timedelta) -> None:
        """Report how a sandbox deadline resolved, for the rollout's metrics.

        Best-effort: a run that survived its deadline must not fail because the report did.
        """
        try:
            await self._track_workflow_event(
                SANDBOX_DEADLINE_EVENT,
                {
                    "run_id": self.context.run_id,
                    "task_id": self.context.task_id,
                    "team_id": self.context.team_id,
                    "origin_product": self.context.origin_product,
                    "outcome": outcome,
                    "reason": reason or "none",
                    "duration_seconds": duration.total_seconds(),
                },
                capture_analytics=False,
            )
        except Exception as e:
            workflow.logger.warning(
                "sandbox_deadline_report_failed",
                extra={"run_id": self.context.run_id, "outcome": outcome, "error": str(e)},
            )

    async def _emit_progress(
        self,
        step: str,
        status: str,
        label: str,
        group: str,
        detail: Optional[str] = None,
        wait: bool = True,
    ) -> None:
        """Emit a structured progress notification. Best-effort.

        The caller-supplied `group` is scoped with the workflow's run id so
        cards never collide across workflow executions (retries, resumes). The
        scoped id is what actually goes on the wire — callers don't need to
        think about uniqueness.
        """
        if self._early_slack_relay_open and group == "setup" and step in _SLACK_SETUP_PROGRESS_STEPS:
            self._forward_slack_setup_step(step, status, label)
        activity_input = EmitProgressInput(
            run_id=self.context.run_id,
            step=step,
            status=status,
            label=label,
            group=f"{group}:{self.context.run_id}",
            detail=detail,
        )
        self._record_progress_step(step, label, group, status)
        emission = asyncio.create_task(self._emit_progress_in_order(self._progress_chain, step, status, activity_input))
        self._progress_chain = emission
        self._pending_progress_activities[emission] = f"{step}:{status}"
        emission.add_done_callback(lambda finished: self._pending_progress_activities.pop(finished, None))
        if wait:
            await emission

    def _forward_slack_setup_step(self, step: str, status: str, label: str) -> None:
        """Show a sandbox setup step in the Slack plan, in the order the steps happen."""
        payload = {"step": step, "status": status, "title": label}
        self._slack_setup_chain = asyncio.create_task(
            self._signal_slack_setup_step_in_order(self._slack_setup_chain, payload)
        )

    async def _signal_slack_setup_step_in_order(
        self, previous: "asyncio.Task[None] | None", payload: dict[str, str]
    ) -> None:
        if previous is not None:
            await asyncio.wait([previous])
        if not self._current_slack_relay_workflow_id:
            return
        try:
            handle = workflow.get_external_workflow_handle(self._current_slack_relay_workflow_id)
            await handle.signal(SlackAgentDesignRelayWorkflow.setup_step, payload)
        except Exception as e:
            workflow.logger.debug(
                "slack_setup_step_forward_failed",
                extra={"run_id": self.context.run_id, "error": str(e)},
            )

    async def _emit_progress_in_order(
        self,
        previous: "asyncio.Task[None] | None",
        step: str,
        status: str,
        activity_input: EmitProgressInput,
    ) -> None:
        if previous is not None:
            await asyncio.wait([previous])
        await self._run_progress_activity(step, status, activity_input)

    async def _run_progress_activity(self, step: str, status: str, activity_input: EmitProgressInput) -> bool:
        try:
            await workflow.execute_activity(
                emit_progress_activity,
                activity_input,
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except Exception as e:
            self._log_progress_failure(step, status, e)
            return False
        return True

    def _record_progress_step(self, step: str, label: str, group: str, status: str) -> None:
        if status == "in_progress":
            self._current_progress_step = (step, label, group)
        elif status in {"completed", "failed"}:
            if self._current_progress_step and self._current_progress_step[0] == step:
                self._current_progress_step = None

    def _log_progress_failure(self, step: str, status: str, error: BaseException) -> None:
        workflow.logger.warning(
            "emit_progress_failed",
            extra={
                "run_id": self.context.run_id,
                "step": step,
                "status": status,
                "error": str(error),
            },
        )

    async def _flush_pending_progress_activities(self) -> None:
        chain = self._progress_chain
        if chain is None or chain.done():
            return
        _, unfinished = await asyncio.wait([chain], timeout=_PENDING_PROGRESS_FLUSH_SECONDS)
        if unfinished:
            workflow.logger.warning(
                "emit_progress_flush_timed_out",
                extra={
                    "run_id": self.context.run_id,
                    "pending_cards": list(self._pending_progress_activities.values()),
                },
            )

    async def _update_task_run_status(
        self,
        status: str,
        error_message: Optional[str] = None,
        run_id: Optional[str] = None,
        timed_out_inactivity: bool = False,
        error_type: Optional[str] = None,
        timeout_marker: Optional[str] = None,
        failed_activity_type: Optional[str] = None,
        failed_activity_retry_state: Optional[str] = None,
    ) -> None:
        if (
            status in ("completed", "cancelled", "failed")
            and self._agent_egress_observation_task is not None
            and workflow.patched("agent-egress-stop-before-terminal-status")
        ):
            await self._stop_egress_observation()
        seconds_since_last_agent_heartbeat = (
            (workflow.now() - self._last_agent_heartbeat_at).total_seconds() if self._last_agent_heartbeat_at else None
        )
        await workflow.execute_activity(
            update_task_run_status,
            UpdateTaskRunStatusInput(
                run_id=run_id if run_id is not None else self.context.run_id,
                status=status,
                error_message=error_message,
                timed_out_inactivity=timed_out_inactivity,
                error_type=error_type,
                timeout_marker=timeout_marker,
                agent_active_at_termination=self._agent_active,
                end_of_turn_received=self._end_of_turn_received,
                last_agent_heartbeat_at=(
                    self._last_agent_heartbeat_at.isoformat() if self._last_agent_heartbeat_at else None
                ),
                seconds_since_last_agent_heartbeat=seconds_since_last_agent_heartbeat,
                sandbox_backend=self._context.sandbox_backend if self._context else None,
                failed_activity_type=failed_activity_type,
                failed_activity_retry_state=failed_activity_retry_state,
            ),
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _run_credential_refresh_until_sandbox_gone(self, sandbox_id: str) -> None:
        exit_reason = await run_credential_refresh_loop(
            self.context, sandbox_id, on_sandbox_gone=self._record_sandbox_exit_reason
        )
        if exit_reason == CredentialRefreshExitReason.SANDBOX_GONE:
            workflow.logger.warning(
                "sandbox_gone_detected",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
            )
            self._sandbox_gone = True
        elif exit_reason == CredentialRefreshExitReason.CREDENTIALS_UNAVAILABLE:
            workflow.logger.warning(
                "credential_refresh_stopped_credentials_unavailable",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
            )
        elif exit_reason == CredentialRefreshExitReason.TASK_GONE:
            workflow.logger.warning(
                "task_rows_gone_detected",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
            )
            # Ends the main loop through the sandbox-gone event; the status update on that
            # path then fails non-retryably (the rows are gone), failing the workflow instead
            # of leaving it waiting on signals that can never arrive.
            self._sandbox_gone = True

    def _record_sandbox_exit_reason(self, sandbox_exit_reason: str | None) -> None:
        self._sandbox_exit_reason = sandbox_exit_reason

    def _onboarding_exit_is_failure(self) -> bool:
        """Whether a non-signal exit should terminalize an onboarding run as FAILED.

        Onboarding runs are one-shot: nobody resumes them, so a run that stopped without
        delivering anything is a failed setup and must read as one. A run that already
        opened its PR did deliver, and the wizard keys its success headline and PR CTA off
        the terminal status, so downgrading that run would report a failed install over a
        perfectly good PR. Other origins keep completing either way, because their resume
        flows treat the stopped run as the resumable snapshot.

        `_pr_progress_emitted` only ever flips inside the CI follow-up loop's `get_pr_context`
        call, so a false latch means "no PR" only once that loop has actually looked. A run
        whose loop never ran (disabled for the org, or the exit landed inside the first
        `CI_FOLLOW_UP_DELAY`) has no observation either way, and downgrading on the unobserved
        latch would report a failed install over a PR sitting on the user's repo. Requiring a
        completed follow-up round makes the downgrade evidence-based; a run that never intended
        to open a PR needs no observation, since there is nothing for it to have delivered.
        """
        if self.context.origin_product != _ONBOARDING_ORIGIN_PRODUCT:
            return False
        if self._pr_progress_emitted:
            return False
        return not self.context.create_pr or self._ci_repetitions > 0

    def _delivered_pr_watch_complete(self) -> bool:
        return (
            self.context.origin_product == _ORIGIN_PRODUCT_SIGNAL_REPORT
            and self._pr_progress_emitted
            and self._last_turn_succeeded
            and self._end_of_turn_received is True
            and self._agent_active is False
            and self._pending_followup is None
            and not self._pending_followups
            and self._pending_babysit is None
        )

    def _agent_lost_mid_turn(self) -> bool:
        """True only when an open turn is backed by evidence the agent was still working.

        `agent_state_changed(False)` is the only report that a turn ended, so a run that sent
        one has finished even if a later signal reopened the turn.
        """
        return self._end_of_turn_received is False and self._agent_active is not False

    def _agent_lost_exit_is_failure(self) -> bool:
        """Whether a lost agent should terminalize the run as FAILED.

        Workflow-origin runs only. A workflow step waits on the run's terminal status, so a turn
        that never finished has to read as a failure or the step continues on work that never
        happened. Every other origin ends this way routinely: an attended run answers its user and
        then idles out with the turn still open, and a background one leaves the stopped run as the
        snapshot its resume flow picks up. Failing those reports breakage to the person reading the
        task list when nothing broke.
        """
        return self.context.origin_product == _WORKFLOW_ORIGIN_PRODUCT and self._agent_lost_mid_turn()

    async def _mark_sandbox_gone(self) -> None:
        if self._sandbox_exit_reason is None and self._sandbox_exit_reason_lookup_id is not None:
            self._sandbox_exit_reason = await self._lookup_sandbox_exit_reason(self._sandbox_exit_reason_lookup_id)
            if self._task_completed:
                return
        # A sandbox that vanished mid-turn took the agent's work with it, which only a workflow step
        # needs told; see _agent_lost_exit_is_failure. Mid-setup it is a failed setup for
        # onboarding; see _onboarding_exit_is_failure for the open-PR exemption.
        agent_lost = self._agent_lost_exit_is_failure()
        self._completion_status = "failed" if agent_lost or self._onboarding_exit_is_failure() else "completed"
        self._completion_error = sandbox_gone_error_message(self._sandbox_exit_reason)
        self._completion_timeout_marker = SANDBOX_GONE_STATE_KEY
        self._task_completed = True

    async def _rotate_sandbox_before_deadline(
        self,
        old_sandbox_id: str,
        relay_task: asyncio.Task[None] | None,
        credential_refresh_task: asyncio.Task[None] | None,
    ) -> SandboxRotation:
        await self._stop_egress_observation()
        maintain_egress = self.context.agent_egress_maintain_for_run and workflow.patched(
            "agent-egress-enrollment-handoff"
        )
        if not maintain_egress:
            self.context.agent_egress_observation_config = None
            self.context.agent_egress_enrollment_enabled = False
            self.context.agent_egress_maintain_for_run = False
        result = await self._rotate_sandbox(old_sandbox_id, relay_task, credential_refresh_task)
        if maintain_egress and result.routing_restored and not self._task_completed:
            self._agent_egress_observation_task = asyncio.create_task(
                self._observe_egress(result.sandbox_id or old_sandbox_id)
            )
        return result

    async def _rotate_sandbox(
        self,
        old_sandbox_id: str,
        relay_task: asyncio.Task[None] | None,
        credential_refresh_task: asyncio.Task[None] | None,
    ) -> SandboxRotation:
        """Move the run onto a replacement sandbox built from a snapshot of the current one.

        Every failure leaves the run on the sandbox it already had, which still has the lead
        time left on its clock — a better place to be than half-way onto a replacement.

        Both background tasks are bound to one sandbox and have to move with it. The credential
        refresh loop is the sharper of the two: left watching the old sandbox, it reads the
        cleanup below as SANDBOX_GONE and ends a run that is now healthy on the replacement.

        Clients never hold the sandbox URL — they read the run's Redis stream through Django and
        send commands the same way — so the swap needs no client involvement beyond keeping that
        stream fed.
        """
        self._resume_snapshot_invalidated = False
        activity_count = self._sandbox_activity_count
        # A replacement built from a snapshot without a baseline (its restore failed) restores from
        # storage, so storage must hold the snapshot's memory first. Taken after the activity count,
        # so agent activity during the persist abandons the rotation.
        if self._agent_memory_persist_enabled:
            budget_deadline = (
                self._sandbox_ttl_expires_at - _ROTATION_SNAPSHOT_RESERVE if self._sandbox_ttl_expires_at else None
            )
            drained = await self._drain_agent_memory_persist_task(timeout=self._time_left(budget_deadline))
            budget = self._time_left(budget_deadline)
            if not drained or (budget is not None and budget <= timedelta(0)):
                workflow.logger.warning(
                    "agent_memory_rotation_persist_skipped",
                    extra={"run_id": self.context.run_id, "sandbox_id": old_sandbox_id, "drained": drained},
                )
            elif not await self._persist_agent_memory(old_sandbox_id, reason="ttl_rotation", budget=budget):
                # Without that save, such a replacement would restore older stored files over newer ones.
                return SandboxRotation(
                    relay_task=relay_task,
                    credential_refresh_task=credential_refresh_task,
                    reason="memory_persist_failed",
                )
        snapshot = await self._create_resume_snapshot_output(old_sandbox_id, reason="ttl_rotation", allow_pruning=False)
        if snapshot is None or not snapshot.external_id:
            return SandboxRotation(
                relay_task=relay_task, credential_refresh_task=credential_refresh_task, reason="snapshot_missing"
            )

        if self._sandbox_activity_count != activity_count:
            return SandboxRotation(
                relay_task=relay_task,
                credential_refresh_task=credential_refresh_task,
                reason="activity_during_snapshot",
            )

        self.context.state = {
            **(self.context.state or {}),
            "snapshot_external_id": snapshot.external_id,
            "snapshot_kind": RESUME_SNAPSHOT_KIND,
            "snapshot_mount_path": snapshot.snapshot_mount_path,
            "snapshot_expires_at": snapshot.expires_at,
            "same_run_resume": True,
            "same_run_resume_idle": True,
        }
        live_sandbox = PreRotationSandbox(
            sandbox_id=old_sandbox_id,
            sandbox_url=self._sandbox_url,
            connect_token=self._sandbox_connect_token,
            jwt_kid=self._sandbox_jwt_kid,
            ttl_expires_at=self._sandbox_ttl_expires_at,
            ttl_snapshot_taken=self._sandbox_ttl_snapshot_taken,
        )

        if credential_refresh_task is not None:
            await self._cancel_relay(credential_refresh_task)
            credential_refresh_task = None

        check_activity_before_boot = _check_rotation_activity_before_boot()
        try:
            try:
                sandbox_output = await self._get_sandbox_for_repository()
                if check_activity_before_boot and self._sandbox_activity_count != activity_count:
                    return await self._abandon_rotation(
                        live_sandbox, reason="activity_during_handoff", snapshot_activity_count=activity_count
                    )
                await self._start_agent_server(sandbox_output)
            finally:
                if relay_task is not None:
                    await self._cancel_relay(relay_task)
                    relay_task = None
        except Exception as e:
            workflow.logger.warning(
                "sandbox_rotation_failed",
                extra={
                    "run_id": self.context.run_id,
                    "sandbox_id": old_sandbox_id,
                    "error": str(e),
                    **self._activity_error_properties(e),
                },
            )
            return await self._abandon_rotation(
                live_sandbox,
                reason="provision_failed",
                snapshot_activity_count=activity_count,
            )

        if not sandbox_output.used_snapshot:
            # Provisioning reports success for a replacement it had to build without the
            # snapshot — a dead restore it fell back from, or a provider-side downgrade. That
            # sandbox holds the branch head, not the run's working tree, so completing the
            # rotation would destroy the only copy of the agent's uncommitted work and then
            # tell the user the session carried over.
            workflow.logger.warning(
                "sandbox_rotation_abandoned_without_snapshot",
                extra={
                    "run_id": self.context.run_id,
                    "sandbox_id": old_sandbox_id,
                    "replacement_sandbox_id": sandbox_output.sandbox_id,
                },
            )
            return await self._abandon_rotation(
                live_sandbox,
                reason="snapshot_unused",
                snapshot_activity_count=activity_count,
            )

        if not check_activity_before_boot and self._sandbox_activity_count != activity_count:
            return await self._abandon_rotation(
                live_sandbox, reason="activity_during_handoff", snapshot_activity_count=activity_count
            )

        self._sandbox_url = sandbox_output.sandbox_url
        self._sandbox_connect_token = sandbox_output.connect_token
        self._sandbox_jwt_kid = sandbox_output.jwt_kid
        self._sandbox_id_for_cleanup = sandbox_output.sandbox_id
        relay_task = self._spawn_event_relay(
            sandbox_output.sandbox_url, sandbox_output.connect_token, sandbox_output.sandbox_id
        )
        credential_refresh_task = self._spawn_credential_refresh(sandbox_output.sandbox_id)
        await self._cleanup_sandbox(old_sandbox_id, complete_stream=False)
        workflow.logger.info(
            "sandbox_rotated",
            extra={
                "run_id": self.context.run_id,
                "previous_sandbox_id": old_sandbox_id,
                "sandbox_id": sandbox_output.sandbox_id,
                "used_snapshot": sandbox_output.used_snapshot,
            },
        )
        return SandboxRotation(
            sandbox_id=sandbox_output.sandbox_id,
            relay_task=relay_task,
            credential_refresh_task=credential_refresh_task,
            snapshot_saved=True,
        )

    async def _abandon_rotation(
        self, live: PreRotationSandbox, *, reason: str, snapshot_activity_count: int | None = None
    ) -> SandboxRotation:
        """Back out of a rotation and put the run back on the sandbox it already had.

        Provisioning publishes the replacement's connection details as soon as that sandbox
        exists, so backing out means tearing it down and pointing the run's persisted routing,
        event relay and credential refresh loop at the original again.
        """
        abandoned = self._sandbox_id_for_cleanup
        routing_restored = True
        if abandoned and abandoned != live.sandbox_id:
            await self._cleanup_sandbox(abandoned, complete_stream=False)
            if live.sandbox_url:
                routing_restored = await self._restore_sandbox_connection_state(
                    live.sandbox_id, live.sandbox_url, live.connect_token, live.jwt_kid
                )
        self._sandbox_id_for_cleanup = live.sandbox_id
        self._sandbox_jwt_kid = live.jwt_kid
        self._sandbox_ttl_expires_at = live.ttl_expires_at
        self._sandbox_ttl_snapshot_taken = live.ttl_snapshot_taken
        relay_task = (
            self._spawn_event_relay(live.sandbox_url, live.connect_token, live.sandbox_id) if live.sandbox_url else None
        )
        return SandboxRotation(
            relay_task=relay_task,
            credential_refresh_task=self._spawn_credential_refresh(live.sandbox_id),
            routing_restored=routing_restored,
            snapshot_saved=not self._resume_snapshot_invalidated
            and (snapshot_activity_count is None or self._sandbox_activity_count == snapshot_activity_count),
            reason=reason,
        )

    def _spawn_credential_refresh(self, sandbox_id: str) -> asyncio.Task[None] | None:
        if not (
            self.context.has_github_credentials
            or self._read_access_credential_refresh_enabled()
            or self._git_egress_required()
        ):
            return None
        return asyncio.ensure_future(self._run_credential_refresh_until_sandbox_gone(sandbox_id))

    def _read_access_credential_refresh_enabled(self) -> bool:
        if not self.context.github_read_access:
            return False
        started_on_unpatched_build = workflow.info().start_time >= _CREDENTIAL_REFRESH_READ_ACCESS_UNPATCHED_SINCE
        if started_on_unpatched_build:
            return True
        return workflow.patched(_PATCH_ID_CREDENTIAL_REFRESH_READ_ACCESS)

    async def _restore_sandbox_connection_state(
        self, sandbox_id: str, sandbox_url: str, connect_token: str | None, jwt_kid: str | None
    ) -> bool:
        try:
            await workflow.execute_activity(
                restore_sandbox_connection_state,
                RestoreSandboxConnectionStateInput(
                    run_id=self.context.run_id,
                    sandbox_id=sandbox_id,
                    sandbox_url=sandbox_url,
                    connect_token=connect_token,
                    jwt_kid=jwt_kid,
                ),
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except Exception as e:
            workflow.logger.exception(
                "restore_sandbox_connection_state_failed",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id, "error": str(e)},
            )
            return False
        return True

    def _spawn_event_relay(
        self, sandbox_url: str, connect_token: str | None, sandbox_id: str | None
    ) -> asyncio.Task[None] | None:
        """Start whichever event pump this run needs, or None when the sandbox posts its own
        events and nothing has to tail them.

        Sequenced ingest streams events straight to Redis, bypassing the SSE relay that normally
        fans out the Slack agent-design signals, so that case tails the Redis stream instead.
        """
        if not self.context.sandbox_event_ingest_enabled:
            return asyncio.ensure_future(self._relay_sandbox_events(sandbox_url, connect_token, sandbox_id=sandbox_id))
        if self._is_agent_design_enabled:
            return asyncio.ensure_future(self._relay_agent_design_signals())
        return None

    async def _relay_sandbox_events(
        self, sandbox_url: str, connect_token: str | None, sandbox_id: str | None = None
    ) -> None:
        """Start the SSE relay activity as a concurrent task (best-effort)."""
        try:
            relay_input = RelaySandboxEventsInput(
                run_id=self.context.run_id,
                task_id=self.context.task_id,
                sandbox_url=sandbox_url,
                sandbox_connect_token=connect_token,
                team_id=self.context.team_id,
                distinct_id=self.context.distinct_id,
                sandbox_id=sandbox_id,
                slack_thread_context=self._slack_thread_context,
                is_agent_design_enabled=self._is_agent_design_enabled,
                stream_generation=self.context.stream_generation,
            )
            sandbox_gone = await workflow.execute_activity(
                relay_sandbox_events_deferred_completion,
                relay_input,
                start_to_close_timeout=RELAY_SANDBOX_EVENTS_START_TO_CLOSE_TIMEOUT,
                schedule_to_close_timeout=RELAY_SANDBOX_EVENTS_START_TO_CLOSE_TIMEOUT,
                heartbeat_timeout=timedelta(minutes=2),
                # A worker restart (deploy, eviction) kills the in-flight attempt while
                # the sandbox agent keeps working — without retries the event stream is
                # orphaned for good and the run looks dead to the user. Retrying is safe:
                # the agent server buffers events while no relay is attached and replays
                # them on reconnect. Terminal conditions (sandbox gone, reconnect budget
                # exhausted) return cleanly, and application-level failures that write an
                # error sentinel to the stream raise non-retryable ApplicationError, so
                # retries only cover attempt-level deaths where no sentinel was written;
                # schedule_to_close bounds the total.
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(minutes=1),
                    maximum_attempts=0,
                    non_retryable_error_types=["ValueError"],
                ),
                cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL,
            )
            if sandbox_gone is True and not self._task_completed:
                workflow.logger.warning(
                    "relay_sandbox_events_reported_sandbox_gone",
                    extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id},
                )
                self._sandbox_exit_reason_lookup_id = sandbox_id
                self._sandbox_gone = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            workflow.logger.warning(
                "relay_sandbox_events_failed_non_fatal",
                extra={
                    "run_id": self.context.run_id,
                    "error": str(e),
                },
            )

    async def _lookup_sandbox_exit_reason(self, sandbox_id: str) -> str | None:
        try:
            return await workflow.execute_activity(
                get_sandbox_exit_reason,
                GetSandboxExitReasonInput(sandbox_id=sandbox_id),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception as e:
            workflow.logger.warning(
                "sandbox_exit_reason_lookup_failed",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id, "error": str(e)},
            )
            return None

    async def _relay_agent_design_signals(self) -> None:
        """Tail the ingest-populated Redis stream to fan out Slack agent-design signals.

        The flag-on counterpart to ``_relay_sandbox_events``: it reads events from Redis
        rather than the sandbox SSE stream, so it holds no sandbox connection."""
        try:
            relay_input = RelayAgentDesignSignalsInput(
                run_id=self.context.run_id,
                task_id=self.context.task_id,
                slack_thread_context=self._slack_thread_context,
            )
            await workflow.execute_activity(
                relay_agent_design_signals,
                relay_input,
                start_to_close_timeout=RELAY_SANDBOX_EVENTS_START_TO_CLOSE_TIMEOUT,
                schedule_to_close_timeout=RELAY_SANDBOX_EVENTS_START_TO_CLOSE_TIMEOUT,
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5),
                    maximum_interval=timedelta(minutes=1),
                    maximum_attempts=0,
                    non_retryable_error_types=["ValueError"],
                ),
                cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            workflow.logger.warning(
                "relay_agent_design_signals_failed_non_fatal",
                extra={
                    "run_id": self.context.run_id,
                    "error": str(e),
                },
            )

    def _git_egress_required(self) -> bool:
        return self._git_egress_supported and self.context.agent_egress_git_reads

    async def _observe_egress(self, sandbox_id: str) -> None:
        config_path = self.context.agent_egress_observation_config
        if config_path is None:
            return
        sandbox_expires_at = None
        execution_timeout = timedelta(minutes=15)
        if (
            self.context.agent_egress_enrollment_enabled
            and workflow.patched("agent-egress-run-lifetime")
            and self._sandbox_ttl_expires_at is not None
        ):
            sandbox_expires_at = self._sandbox_ttl_expires_at.timestamp()
            execution_timeout = max(self._sandbox_ttl_expires_at - workflow.now(), timedelta()) + timedelta(minutes=1)
        try:
            statuses = await workflow.execute_child_workflow(
                AgentEgressProbeWorkflow.run,
                AgentEgressProbeInput(
                    config_path=config_path,
                    team_id=self.context.team_id,
                    run_id=self.context.run_id,
                    sandbox_id=sandbox_id,
                    enrollment=self.context.agent_egress_enrollment_enabled,
                    sandbox_expires_at=sandbox_expires_at,
                ),
                id=f"agent-egress-observation-{self.context.run_id}-{workflow.uuid4()}",
                task_queue=workflow.info().task_queue,
                execution_timeout=execution_timeout,
                parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
                cancellation_type=ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
            workflow.logger.info(
                "agent_egress_observation_completed", extra={"run_id": self.context.run_id, "statuses": statuses}
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not temporalio.exceptions.is_cancelled_exception(error):
                workflow.logger.warning("agent_egress_observation_failed", extra={"run_id": self.context.run_id})
        if self._git_egress_required() and not self._task_completed and not self._shutting_down:
            self._completion_status = "failed"
            self._completion_error = "Git egress connection was lost"
            self._completion_error_type = "agent_egress_unavailable"
            self._task_completed = True

    async def _stop_egress_observation(self) -> None:
        task = self._agent_egress_observation_task
        if task is not None:
            await self._cancel_relay(task)
            self._agent_egress_observation_task = None

    @staticmethod
    async def _cancel_relay(relay_task: "asyncio.Task[None]") -> None:
        """Cancel the relay task if still running."""
        if relay_task.done():
            return
        relay_task.cancel()
        try:
            await relay_task
        except (asyncio.CancelledError, Exception):
            pass

    @staticmethod
    def _time_left(deadline: datetime | None) -> timedelta | None:
        return None if deadline is None else deadline - workflow.now()

    async def _persist_agent_memory(self, sandbox_id: str, *, reason: str, budget: timedelta | None = None) -> bool:
        """True only when the activity ran and saved the sandbox's memory.

        `budget` bounds the whole activity, queue time and retries included.
        """
        user_id = self.context.task_created_by_id
        if user_id is None:
            return False
        try:
            result = await workflow.execute_activity(
                persist_agent_memory,
                PersistAgentMemoryInput(
                    sandbox_id=sandbox_id,
                    run_id=self.context.run_id,
                    team_id=self.context.team_id,
                    user_id=user_id,
                    reason=reason,
                    actor_user_id=self._agent_memory_last_actor_user_id,
                    identity=MemoryEventIdentity(
                        distinct_id=self.context.distinct_id,
                        organization_id=self.context.organization_id,
                        team_uuid=self.context.team_uuid,
                    ),
                ),
                start_to_close_timeout=(
                    _PERSIST_AGENT_MEMORY_ATTEMPT_TIMEOUT
                    if budget is None
                    else min(_PERSIST_AGENT_MEMORY_ATTEMPT_TIMEOUT, budget)
                ),
                schedule_to_close_timeout=budget,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception as e:
            workflow.logger.warning(
                "agent_memory_persist_failed_non_fatal",
                extra={"run_id": self.context.run_id, "sandbox_id": sandbox_id, "reason": reason, "error": str(e)},
            )
            return False
        if result.error or result.outcome != "persisted":
            workflow.logger.warning(
                "agent_memory_persist_skipped",
                extra={
                    "run_id": self.context.run_id,
                    "sandbox_id": sandbox_id,
                    "reason": reason,
                    "outcome": result.outcome,
                    "error": result.error,
                },
            )
            return False
        return True

    def _agent_memory_eligible(self, resumed: ResumedSandboxState | None) -> bool:
        if resumed is not None and resumed.agent_memory_persist_enabled is not None:
            return resumed.agent_memory_persist_enabled
        return (
            self.context.persist_agent_memory_enabled
            and self.context.mode == "interactive"
            and self.context.task_created_by_id is not None
        )

    def _schedule_agent_memory_persist(self, sandbox_id: str | None) -> None:
        if not self._agent_memory_persist_enabled or sandbox_id is None or self._agent_memory_persist_closed:
            return
        self._agent_memory_sandbox_id = sandbox_id
        if self._turn_completion_signal_count <= self._agent_memory_persisted_turns:
            return
        if self._agent_memory_persist_task is not None and not self._agent_memory_persist_task.done():
            # The running loop re-reads the turn count after each persist, so turns that end while it
            # is in flight coalesce into one trailing persist.
            return
        self._agent_memory_persist_task = asyncio.create_task(self._persist_agent_memory_after_turns())

    async def _persist_agent_memory_after_turns(self) -> None:
        while (
            self._agent_memory_persist_enabled
            and not self._agent_memory_persist_closed
            and self._agent_memory_sandbox_id is not None
            and self._turn_completion_signal_count > self._agent_memory_persisted_turns
        ):
            persisted_through = self._turn_completion_signal_count
            await self._persist_agent_memory(self._agent_memory_sandbox_id, reason="turn_completed")
            self._agent_memory_persisted_turns = persisted_through

    async def _drain_agent_memory_persist_task(self, timeout: timedelta | None = None) -> bool:
        """Wait for an in-flight per-turn persist. False when it is still running after `timeout`."""
        task = self._agent_memory_persist_task
        if task is None or task.done():
            return True
        # A per-turn persist that finished after the next one would write older file contents over newer ones.
        if timeout is not None:
            if timeout <= timedelta(0):
                return False
            try:
                await workflow.wait_condition(task.done, timeout=timeout)
            except TimeoutError:
                return False
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        return True

    async def _persist_agent_memory_at_teardown(self, sandbox_id: str) -> None:
        self._agent_memory_persist_closed = True
        await self._drain_agent_memory_persist_task()
        await self._persist_agent_memory(sandbox_id, reason="teardown")

    async def _create_resume_snapshot(self, sandbox_id: str, *, reason: str, allow_pruning: bool) -> bool:
        result = await self._create_resume_snapshot_output(sandbox_id, reason=reason, allow_pruning=allow_pruning)
        return bool(result and result.external_id)

    async def _create_resume_snapshot_output(
        self, sandbox_id: str, *, reason: str, allow_pruning: bool
    ) -> CreateResumeSnapshotOutput | None:
        """Create a snapshot for interactive sandbox resume. None when the activity itself failed."""
        try:
            result = await workflow.execute_activity(
                create_resume_snapshot,
                CreateResumeSnapshotInput(
                    sandbox_id=sandbox_id,
                    run_id=self.context.run_id,
                    reason=reason,
                    allow_pruning=allow_pruning,
                    ttl_days=self.context.resume_snapshot_ttl_days,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if result.external_id:
                workflow.logger.info(
                    "resume_snapshot_created",
                    extra={
                        "run_id": self.context.run_id,
                        "sandbox_id": sandbox_id,
                        "reason": reason,
                        "snapshot_external_id": result.external_id,
                        "duration_ms": result.duration_ms,
                    },
                )
                return result
            elif result.error:
                workflow.logger.warning(
                    "resume_snapshot_skipped",
                    extra={
                        "run_id": self.context.run_id,
                        "sandbox_id": sandbox_id,
                        "reason": reason,
                        "duration_ms": result.duration_ms,
                        "error": result.error,
                    },
                )
                return result
        except Exception as e:
            workflow.logger.warning(
                "resume_snapshot_failed_non_fatal",
                extra={
                    "run_id": self.context.run_id,
                    "sandbox_id": sandbox_id,
                    "reason": reason,
                    "error": str(e),
                },
            )
            return None
        return result

    async def _trigger_snapshot_workflow(self) -> None:
        github_integration_id = self.context.github_integration_id
        repository = self.context.repository
        if github_integration_id is None or repository is None:
            workflow.logger.info("Skipping snapshot workflow — no repository configured")
            return

        workflow_id = f"create-snapshot-for-repository-{github_integration_id}-{repository.replace('/', '-')}"

        await workflow.start_child_workflow(
            workflow="create-snapshot-for-repository",
            arg=CreateSnapshotForRepositoryInput(
                github_integration_id=github_integration_id,
                repository=repository,
                team_id=self.context.team_id,
            ),
            id=workflow_id,
            task_queue=settings.TASKS_TASK_QUEUE,
            parent_close_policy=ParentClosePolicy.ABANDON,  # This will allow the snapshot workflow to continue even if the task workflow fails or closes
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    async def _post_slack_update(self, sandbox_cleaned: bool = False) -> None:
        if not self._slack_thread_context:
            return
        await workflow.execute_activity(
            post_slack_update,
            PostSlackUpdateInput(
                run_id=self.context.run_id,
                slack_thread_context=self._slack_thread_context,
                sandbox_cleaned=sandbox_cleaned,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

    async def _resolve_agent_design_flag(self) -> bool:
        if not self._slack_thread_context:
            return False
        integration_id = self._slack_thread_context.get("integration_id")
        if not integration_id:
            return False
        try:
            return await workflow.execute_activity(
                is_slack_app_agent_design_enabled_for_task_activity,
                IsSlackAppAgentDesignEnabledForTaskActivityInput(
                    integration_id=int(integration_id),
                    run_id=self.context.run_id,
                ),
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception:
            # Fail closed.
            workflow.logger.warning("slack_app_agent_design_flag_eval_failed", extra={"run_id": self.context.run_id})
            return False

    @temporalio.workflow.signal
    async def complete_task(self, status: str = "completed", error_message: Optional[str] = None) -> None:
        self._completion_status = status
        self._completion_error = error_message
        # Completion signals come from the agent reporting its own terminal state
        # through the run PATCH endpoint (which flips the row first, so the status
        # activity usually sees no transition and skips its capture).
        self._completion_error_type = "agent_reported" if status == "failed" else None
        self._completion_failed_activity_type = None
        self._completion_failed_activity_retry_state = None
        self._task_completed = True

    # ─── Slack agent-design streaming ─── (per-turn signals from relay_sandbox_events)

    @temporalio.workflow.signal
    async def turn_started(self, payload: dict[str, Any]) -> None:
        if not self._is_agent_design_enabled:
            return
        if self._early_slack_relay_open:
            # The relay started during provisioning already streams the first turn.
            self._early_slack_relay_open = False
            return
        # Any orphaned previous-turn child times out on its own.
        slack_ctx = payload.get("slack_thread_context") or self._slack_thread_context or {}
        if not slack_ctx:
            return
        await self._start_slack_agent_design_relay(slack_ctx, message_id=payload.get("message_id"))

    async def _start_slack_agent_design_relay(
        self,
        slack_ctx: dict[str, Any],
        setup_title: Optional[str] = None,
        message_id: Optional[str] = None,
        person_message: Optional[str] = None,
    ) -> None:
        relay_workflow_id = f"slack-agent-design-relay-{self.context.run_id}-{workflow.uuid4()}"
        self._current_slack_relay_workflow_id = relay_workflow_id
        await workflow.start_child_workflow(
            SlackAgentDesignRelayWorkflow.run,
            SlackAgentDesignRelayInput(
                slack_thread_context=slack_ctx,
                run_id=self.context.run_id,
                setup_title=setup_title,
                message_id=message_id,
                person_message=person_message,
            ),
            id=relay_workflow_id,
            task_queue=workflow.info().task_queue,
            # Cancel on parent close so the relay's finally block runs
            # stop_slack_agent_design_stream — otherwise the plan-block
            # stream is orphaned until Slack's own GC.
            parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
            # The first turn's relay also spans provisioning, and a coding turn can run for hours.
            execution_timeout=timedelta(hours=6),
        )

    async def _forward_to_slack_relay(self, signal: Callable[..., Any], arg: Any, failure_event: str) -> None:
        if not self._is_agent_design_enabled or not self._current_slack_relay_workflow_id:
            return
        try:
            handle = workflow.get_external_workflow_handle(self._current_slack_relay_workflow_id)
            await handle.signal(signal, arg)
        except Exception as e:
            # Child already gone — drop the update.
            workflow.logger.debug(
                failure_event,
                extra={"run_id": self.context.run_id, "error": str(e)},
            )

    @temporalio.workflow.signal
    async def agent_status_update(self, payload: dict[str, Any]) -> None:
        """Forward a {phase} tool-call update to the current per-turn child."""
        await self._forward_to_slack_relay(
            SlackAgentDesignRelayWorkflow.agent_status_update, payload, "slack_status_forward_failed"
        )

    @temporalio.workflow.signal
    async def agent_text_delta(self, text: str) -> None:
        await self._forward_to_slack_relay(
            SlackAgentDesignRelayWorkflow.agent_text_delta, text, "slack_text_forward_failed"
        )

    @temporalio.workflow.signal
    async def agent_final_text(self, payload: dict[str, Any]) -> None:
        await self._forward_to_slack_relay(
            SlackAgentDesignRelayWorkflow.agent_final_text, payload, "slack_final_text_forward_failed"
        )

    @temporalio.workflow.signal
    async def turn_completed(self, trace_id: str | None = None) -> None:
        if not self._is_agent_design_enabled or not self._current_slack_relay_workflow_id:
            return
        relay_id = self._current_slack_relay_workflow_id
        self._current_slack_relay_workflow_id = None
        try:
            handle = workflow.get_external_workflow_handle(relay_id)
            await handle.signal(SlackAgentDesignRelayWorkflow.complete_turn, trace_id)
        except Exception as e:
            workflow.logger.debug(
                "slack_status_complete_failed",
                extra={"run_id": self.context.run_id, "error": str(e)},
            )

    @temporalio.workflow.signal
    async def heartbeat(self, agent_active: bool = False) -> None:
        if not agent_active:
            return
        now = workflow.now()
        self._heartbeat_received = True
        self._last_active_time = now
        self._last_agent_heartbeat_at = now
        self._sandbox_rotation_idle = False
        self._sandbox_activity_count += 1

    @temporalio.workflow.signal
    async def client_activity(self) -> None:
        self._client_activity_received = True
        self._last_active_time = workflow.now()

    @temporalio.workflow.signal
    async def agent_state_changed(self, agent_active: bool) -> None:
        self._sandbox_rotation_idle = not agent_active
        if agent_active:
            self._sandbox_activity_count += 1
        self._agent_active = agent_active
        self._end_of_turn_received = not agent_active
        self._last_turn_succeeded = False
        if not agent_active:
            self._turn_completion_signal_count += 1
            self._turn_ended_received = True

    @temporalio.workflow.signal
    async def agent_turn_completed(self, succeeded: bool = False) -> None:
        self._last_turn_succeeded = self._agent_active is False and succeeded

    @temporalio.workflow.signal
    async def agent_command_dispatched(self) -> None:
        self._record_first_command_dispatched()

    @temporalio.workflow.signal
    async def agent_activity_observed(self) -> None:
        self._record_first_agent_activity()

    @temporalio.workflow.signal
    async def send_followup_message(
        self,
        message: str | None = None,
        artifact_ids: Optional[list[str]] = None,
        message_id: str | bool | None = None,
        actor_user_id: Optional[int] = None,
        message_context: Optional[dict[str, Any]] = None,
    ) -> None:
        # The third positional field is a message ID for current senders, but
        # replayed steering histories may contain a boolean in that slot.
        legacy_steer = message_id if isinstance(message_id, bool) else False
        stable_message_id = message_id if isinstance(message_id, str) else None
        self._queue_followup_message(
            message,
            artifact_ids,
            actor_user_id=actor_user_id,
            message_id=stable_message_id,
            message_context=message_context,
            steer=legacy_steer,
        )

    @temporalio.workflow.signal(name=SEND_STEER_SIGNAL)
    async def send_steer_message(
        self,
        message: str | None = None,
        artifact_ids: Optional[list[str]] = None,
        message_id: str | None = None,
        actor_user_id: int | None = None,
        message_context: dict[str, Any] | None = None,
    ) -> None:
        self._queue_followup_message(
            message,
            artifact_ids,
            actor_user_id=actor_user_id,
            message_id=message_id,
            message_context=message_context,
            steer=True,
        )

    @temporalio.workflow.query(name=STEERING_PROTOCOL_QUERY)
    def steering_protocol_version(self) -> int:
        return STEERING_PROTOCOL_VERSION

    def _queue_followup_message(
        self,
        message: str | None,
        artifact_ids: Optional[list[str]],
        actor_user_id: int | None = None,
        message_id: str | None = None,
        message_context: dict[str, Any] | None = None,
        *,
        steer: bool,
    ) -> None:
        # Log signal arrival so we can correlate it with the adapter's "begin dispatch"
        # log below — gaps between the two point at workflow-loop backpressure.
        context = self._context
        workflow.logger.info(
            "send_followup_signal_received",
            extra={
                "run_id": context.run_id if context is not None else None,
                "message_length": len(message or ""),
                "artifact_count": len(artifact_ids or []),
            },
        )
        if self._shutting_down:
            workflow.logger.warning(
                "send_followup_signal_rejected_closing",
                extra={"run_id": context.run_id if context is not None else None},
            )
            return
        if message_id:
            dedupe_key = _message_dedupe_key(message_id, actor_user_id, message_context)
            if dedupe_key in self._accepted_message_id_set:
                return
            if len(self._accepted_message_ids) >= MAX_ACCEPTED_MESSAGE_IDS:
                oldest_key = self._accepted_message_ids.pop(0)
                self._accepted_message_id_set.discard(oldest_key)
            self._accepted_message_ids.append(dedupe_key)
            self._accepted_message_id_set.add(dedupe_key)

        pending_followup = PendingFollowup(
            message=message,
            artifact_ids=artifact_ids or [],
            actor_user_id=actor_user_id,
            message_id=message_id,
            context=message_context if isinstance(message_context, dict) else {},
            steer=steer,
            sequence=self._next_followup_sequence,
        )
        self._next_followup_sequence += 1
        self._pending_followups.append(pending_followup)

    async def _send_followup_to_sandbox(
        self,
        message: str | None,
        artifact_ids: list[str],
        actor_user_id: int | None = None,
        message_id: str | None = None,
        context: dict[str, Any] | None = None,
        *,
        steer: bool = False,
        user_originated: bool = True,
    ) -> str | None:
        if not steer and self.context.task_runtime == "pi":
            self._record_first_command_dispatched()
        workflow.logger.info(
            "send_followup_dispatch_begin",
            extra={
                "run_id": self.context.run_id,
                "message_length": len(message or ""),
                "artifact_count": len(artifact_ids),
            },
        )
        try:
            max_attempts = 1 if self.context.task_runtime == "pi" else SEND_FOLLOWUP_MAX_ATTEMPTS
            turn_completion_count = self._turn_completion_signal_count
            outcome = await workflow.execute_activity(
                send_followup_to_sandbox,
                SendFollowupToSandboxInput(
                    run_id=self.context.run_id,
                    message=message,
                    posthog_mcp_scopes=self._posthog_mcp_scopes,
                    artifact_ids=artifact_ids,
                    message_id=message_id or str(workflow.uuid4()),
                    actor_user_id=actor_user_id,
                    context=context,
                    steer=steer,
                    max_attempts=max_attempts,
                ),
                start_to_close_timeout=timedelta(minutes=35),
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5),
                    maximum_attempts=max_attempts,
                ),
            )
            # A delivered message opens a turn: the first heartbeat may lag or be throttled away.
            if outcome != STEER_DECLINED_OUTCOME:
                completion_arrived = self._turn_completion_signal_count != turn_completion_count
                if outcome == TURN_IN_FLIGHT_OUTCOME or not completion_arrived:
                    self._end_of_turn_received = False
                    # The ingest plane never reports a turn active, only inactive at its close, so a
                    # stale `False` from the turn that just ended must not carry into this one — it
                    # would permanently hide a lost agent for every later turn of the run.
                    self._agent_active = None
            return outcome
        except Exception as e:
            error_properties = self._activity_error_properties(e)
            cause_message = error_properties.get("cause_error_message")
            workflow.logger.warning(
                "send_followup_to_sandbox_failed",
                extra={
                    "run_id": self.context.run_id,
                    "error": str(e),
                    **error_properties,
                },
            )
            cause = e.cause if isinstance(e, temporalio.exceptions.ActivityError) else None
            run_ending = (
                isinstance(cause, temporalio.exceptions.ApplicationError)
                and cause.type in RUN_ENDING_FOLLOWUP_ERROR_TYPES
            )
            if message_id and (run_ending or self.context.mode == "interactive"):
                dedupe_key = _message_dedupe_key(message_id, actor_user_id, context)
                if dedupe_key in self._accepted_message_id_set:
                    self._accepted_message_id_set.discard(dedupe_key)
                    self._accepted_message_ids.remove(dedupe_key)
            if run_ending:
                assert isinstance(cause, temporalio.exceptions.ApplicationError)
                self._completion_status = "failed"
                self._completion_error = cause.message
                self._completion_error_type = cause.type
                self._completion_failed_activity_type = error_properties.get("temporal_activity_type")
                self._completion_failed_activity_retry_state = error_properties.get("temporal_activity_retry_state")
                self._task_completed = True
                return None
            if self.context.mode == "interactive":
                if user_originated:
                    # A user follow-up can arrive without a message_id, so the card can't hinge on
                    # one; the generated group still gives the user a failure notice instead of a
                    # silently frozen conversation. CI nudges skip it because the copy is user-facing.
                    await self._emit_progress(
                        step="followup_delivery",
                        status="failed",
                        label="Couldn't deliver your message",
                        group=f"followup-delivery:{message_id or workflow.uuid4()}",
                        detail=str(cause_message or e),
                    )
                return None
            self._completion_status = "failed"
            self._completion_error = f"Follow-up delivery failed: {cause_message or e}"
            self._completion_error_type = "followup_delivery_failed"
            self._completion_failed_activity_type = error_properties.get("temporal_activity_type")
            self._completion_failed_activity_retry_state = error_properties.get("temporal_activity_retry_state")
            self._task_completed = True
        return None
