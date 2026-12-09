import os
import re
import copy
import json
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Optional, cast

from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils.functional import Promise

from pydantic import BaseModel, JsonValue

if TYPE_CHECKING:
    from products.signals.backend.facade.trial import TaskTrialAdmission
    from products.slack_app.backend.slack_thread import SlackThreadContext
    from products.tasks.backend.logic.services.sandbox import SandboxResources

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models, router, transaction
from django.db.models.fields.json import KeyTransform
from django.utils import timezone as django_timezone

import structlog
import posthoganalytics

from posthog.event_usage import groups
from posthog.helpers.encrypted_fields import EncryptedJSONStringField
from posthog.integrations import IntegrationManager
from posthog.integrations.lifecycle import sdk_runs_hooks
from posthog.models.activity_logging.model_activity import ModelActivityMixin
from posthog.models.github_integration_base import INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY
from posthog.models.integration import ERROR_TOKEN_REFRESH_FAILED, Integration
from posthog.models.scoping.manager import EnvironmentScopedManager
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.tagged_items_relation import Taggable
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.utils import DeletedMetaFields, UUIDModel
from posthog.storage import object_storage
from posthog.temporal.oauth import PosthogMcpScopes
from posthog.uuidt import uuid7

from products.tasks.backend.constants import (
    DEFAULT_TRUSTED_DOMAINS,
    GITHUB_PR_URL_PREFIX,
    PR_LOOP_ENABLED_STATE_KEY,
    STOPPED_BEFORE_TURN_CLOSED_STATE_KEY,
    is_same_run_resume_state,
)
from products.tasks.backend.dev_stack_image_models import (
    DevStackImageAttempt as DevStackImageAttempt,
    DevStackImageTarget as DevStackImageTarget,
)
from products.tasks.backend.error_telemetry import truncate_error_message
from products.tasks.backend.facade.profiles import (
    GithubAccess,
    GithubResolution,
    NetworkAccess,
    PrAuthorship,
    SourceKind,
    TaskProfile,
    TaskProfileError,
    TaskRunOptions,
    TaskSource,
    check_task_source,
    get_task_profile,
    resolve_task_origin,
)
from products.tasks.backend.feature_flags import (
    is_task_run_stream_presence_gated,
    is_task_run_stream_thin_tail,
    run_stream_presence_gated,
)
from products.tasks.backend.github_api_resume import supports_github_api_resume
from products.tasks.backend.logic.model_access import resolve_model_access
from products.tasks.backend.logic.stream.redis_stream import publish_task_run_stream_event
from products.tasks.backend.metrics import (
    observe_task_run_created,
    observe_task_run_dispatch_callback,
    observe_task_run_refused_beside_live_run,
    observe_task_run_started_beside_live_run,
    observe_task_run_terminal,
)
from products.tasks.backend.pr_urls import read_pr_urls
from products.tasks.backend.redis import dedicated_stream_configured, run_uses_dedicated_stream
from products.tasks.backend.run_options import RunSettings, apply_run_options, run_options_record, validate_run_options
from products.tasks.backend.state_accessors import OwnershipVersion
from products.tasks.backend.storage import TaskRunLog, append_jsonl_object, read_run_log
from products.tasks.backend.task_sources import apply_task_source, idempotency_key_startswith_q

logger = structlog.get_logger(__name__)

SCOUT_TRIAL_ORIGIN_KEY_PREFIX = "scout-trial:"
SCOUT_TRIAL_JUDGE_ORIGIN_KEY_PREFIX = "scout-trial-judge:"


def team_task_logs_s3_prefix(team_id: int) -> str:
    return f"{settings.OBJECT_STORAGE_TASKS_FOLDER}/logs/team_{int(team_id)}/"


def team_task_artifacts_s3_prefix(team_id: int) -> str:
    return f"{settings.OBJECT_STORAGE_TASKS_FOLDER}/artifacts/team_{int(team_id)}/"


def organization_task_sessions_s3_prefix(organization_id: uuid.UUID | str) -> str:
    return f"task-sessions/{uuid.UUID(str(organization_id))}/"


def task_sessions_s3_prefix(organization_id: uuid.UUID | str, task_id: uuid.UUID | str) -> str:
    return f"{organization_task_sessions_s3_prefix(organization_id)}{uuid.UUID(str(task_id))}/"


def execute_after_commit(callback: Callable[[], object]) -> None:
    """Run commit side effects immediately in tests, where TestCase never commits its wrapper transaction."""
    if settings.TEST:
        callback()
    else:
        transaction.on_commit(callback)


LIVE_RUN_STALE_AFTER = timedelta(hours=24)


def log_run_started_beside_live_run(task_run: "TaskRun", live_run_ids: list[uuid.UUID]) -> None:
    observe_task_run_started_beside_live_run(task_run)
    state = task_run.state or {}
    logger.warning(
        "task_run_started_beside_live_run",
        task_id=str(task_run.task_id),
        team_id=task_run.team_id,
        run_id=str(task_run.id),
        live_run_ids=[str(run_id) for run_id in live_run_ids],
        origin_product=task_run.task.origin_product,
        mode=state.get("mode"),
        interaction_origin=state.get("interaction_origin"),
        resume_from_run_id=state.get("resume_from_run_id"),
        prewarmed=bool(state.get("prewarmed")),
    )


LogLevel = Literal["debug", "info", "warn", "error"]
MCPBuiltInAgentKey = Literal["support", "scout", "workflow"]
MCP_BUILT_IN_AGENT_STATE_KEY = "mcp_builtin_agent_key"
MCP_CREDENTIAL_OWNER_STATE_KEY = "mcp_credential_owner_id"
MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY = "mcp_gateway_server_ids"
MCP_TOOL_ALLOWLIST_STATE_KEY = "mcp_tool_allowlist"
TASK_RUN_SUMMARY_STATE_KEY = "task_summary"
PRIOR_RUN_SUMMARY_STATE_KEY = "prior_run_summary"
TASK_RUN_TAGS_STATE_KEY = "task_tags"
TASK_RUN_FINISH_REPORT_STATE_KEY = "finish_report_saved"
ENDED_BY_STALE_SWEEP_STATE_KEY = "ended_by_stale_sweep"
PRIOR_RUN_TAGS_STATE_KEY = "prior_run_tags"

# Stage `Task.create_run` stamps on a person-started signals run, so it resolves a mintable
# gateway product. Keyed by origin value.
INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN: dict[str, str] = {"signal_report": "inbox", "signals_chat": "chat"}
INTERNAL_SIGNALS_AI_STAGE_BY_ORIGIN: dict[str, str] = {"scout_suggestions": "scout_suggestions"}

MCP_BUILT_IN_AGENT_KEY_BY_ORIGIN: dict[str, MCPBuiltInAgentKey] = {
    "support_reply": "support",
    "signals_scout": "scout",
    "scout_suggestions": "scout",
    "workflow": "workflow",
}


def resolve_schema(schema: type[BaseModel] | dict) -> dict:
    if isinstance(schema, dict):
        return schema
    return schema.model_json_schema()


def _has_pending_user_input(state: dict[str, Any]) -> bool:
    return bool(state.get("pending_user_message") or state.get("pending_user_artifact_ids"))


def stamp_pending_user_message_id(state: dict[str, Any], *, refresh: bool = False) -> None:
    if not _has_pending_user_input(state):
        return
    existing = state.get("pending_user_message_id")
    if not refresh and isinstance(existing, str) and existing:
        return
    state["pending_user_message_id"] = str(uuid.uuid4())


def _parse_entry_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


PENDING_FOLLOWUP_MESSAGES_STATE_KEY = "pending_followup_messages"
MAX_PENDING_FOLLOWUP_MESSAGES = 20
MEMORY_READ_METHOD = "_posthog/memory_read"
MAX_MEMORY_READ_FIELD_CHARS = 200
MAX_MEMORY_READS_PER_APPEND = 50
MAX_MEMORY_READ_CLOCK_SKEW = timedelta(minutes=5)
MAX_PENDING_FOLLOWUP_CONTENT_CHARS = 10_000
MAX_PENDING_FOLLOWUP_MESSAGE_ID_CHARS = 128


def _read_pending_followup_messages(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    entries = (state or {}).get(PENDING_FOLLOWUP_MESSAGES_STATE_KEY)
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("content"), str) and entry["content"].strip()
    ]


def _is_hidden_prompt_block(block: dict[str, Any]) -> bool:
    meta = block.get("_meta")
    ui = meta.get("ui") if isinstance(meta, dict) else None
    return bool(ui.get("hidden")) if isinstance(ui, dict) else False


def _session_prompt_texts(entries: list[dict]) -> list[str]:
    texts: list[str] = []
    for entry in entries:
        notification = entry.get("notification")
        if not isinstance(notification, dict) or notification.get("method") != "session/prompt":
            continue
        params = notification.get("params")
        blocks = params.get("prompt") if isinstance(params, dict) else None
        if not isinstance(blocks, list):
            continue
        visible = "\n".join(
            block["text"]
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and not _is_hidden_prompt_block(block)
        ).strip()
        if visible:
            texts.append(visible)
    return texts


def _followup_matches_prompt(content: str, prompt_text: str) -> bool:
    if content == prompt_text:
        return True
    return len(content) >= MAX_PENDING_FOLLOWUP_CONTENT_CHARS and prompt_text.startswith(content)


class TaskOwnershipChangedError(RuntimeError):
    pass


class InvalidTaskOriginError(ValueError):
    pass


class RunAccessMismatchError(ValueError):
    pass


def _repository_access(task: "Task", state: dict) -> tuple:
    from products.tasks.backend.temporal.process_task.utils import (
        PrAuthorshipMode,
        get_pr_authorship_mode,
        resolve_user_github_integration_for_task,
    )

    token_repositories = state.get("github_access_repositories") or state.get("repositories") or []
    authorship = get_pr_authorship_mode(task, state)
    if authorship == PrAuthorshipMode.BOT:
        personal_connection = task.github_user_integration_id
    else:
        user_integration = resolve_user_github_integration_for_task(task, allow_refresh=False)
        personal_connection = user_integration.integration.id if user_integration is not None else None
    return (
        task.github_integration_id,
        personal_connection,
        task.repository_integration_id,
        frozenset(str(name).lower() for name in token_repositories),
        authorship,
    )


def _connected_after(team_id: int, access: tuple, moment: datetime) -> bool:
    from posthog.models.user_integration import UserIntegration

    team_connection, personal_connection, repository_connection, _repositories, _authorship = access
    connection_ids = [connection for connection in (team_connection, repository_connection) if connection is not None]
    team_connections = IntegrationManager.any.get_many(team_id, connection_ids) if connection_ids else {}
    return (
        any(connection.created_at > moment for connection in team_connections.values())
        or UserIntegration.objects.filter(id=personal_connection, created_at__gt=moment).exists()
    )


class TaskGitHubApiResumeError(ValueError):
    def __init__(self) -> None:
        super().__init__("Scoped GitHub API runs cannot be resumed into a successor")


class TaskRunAlreadyLiveError(ValueError):
    def __init__(self) -> None:
        super().__init__("This task already has a run in progress. Wait for it to finish or cancel it first.")


class Channel(TeamScopedRootMixin):
    class ChannelType(models.TextChoices):
        PUBLIC = "public", "Public"
        PERSONAL = "personal", "Personal"
        PRIVATE = "private", "Private"

    class SystemRole(models.TextChoices):
        """Identifies a channel as one of the two system-provisioned spaces, independent
        of its (renameable) name and its (visibility-only) channel_type."""

        PERSONAL = "personal", "Personal"
        GENERAL = "general", "General"

    PERSONAL_CHANNEL_NAME = "me"
    # The label the personal channel is shown under, reserved so no other space can wear it.
    PERSONAL_CHANNEL_LABEL = "personal"
    GENERAL_CHANNEL_NAME = "general"

    @classmethod
    def visible_to_q(cls, user_id: int | None, *, relation: Literal["", "channel", "task__channel"] = "") -> models.Q:
        prefix = {"": "", "channel": "channel__", "task__channel": "task__channel__"}[relation]
        visible_q = models.Q(**{f"{prefix}channel_type": cls.ChannelType.PUBLIC})
        if user_id is not None:
            visible_q |= models.Q(
                **{
                    f"{prefix}channel_type": cls.ChannelType.PERSONAL,
                    f"{prefix}created_by_id": user_id,
                }
            )
            visible_q |= models.Q(
                **{
                    f"{prefix}channel_type": cls.ChannelType.PRIVATE,
                    f"{prefix}memberships__user_id": user_id,
                }
            )
        return models.Q(**{f"{prefix}deleted": False}) & visible_q

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # db_constraint=False on the team/user FKs: posthog_team and posthog_user are written on
    # virtually every request, and adding an FK constraint takes a SHARE ROW EXCLUSIVE lock on
    # them that stalls deploys. Django still enforces the relation and on_delete at the app
    # level (see safe-django-migrations.md).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    name = models.CharField(max_length=128)
    channel_type = models.CharField(max_length=16, choices=ChannelType, default=ChannelType.PUBLIC)
    # Null for ordinary channels. No dedicated unique constraint: provisioning still creates/adopts
    # the general channel by its fixed name, so task_channel_team_name_public_unique (team, name)
    # remains the race guard; task_channel_team_user_personal_unique guards the personal role likewise.
    system_role = models.CharField(max_length=16, null=True, blank=True, choices=SystemRole.choices)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    github_integration = models.ForeignKey(
        "posthog.Integration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"kind": "github"},
    )
    repositories = ArrayField(
        models.CharField(max_length=255),
        default=list,
        db_default=[],
        blank=True,
        help_text="GitHub repositories inherited by new tasks in this channel",
    )
    auto_archive_after_days = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Archive inactive tasks in this channel after this many days. Null disables automatic archiving.",
    )
    deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_channel"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "name"],
                condition=models.Q(channel_type="public", deleted=False),
                name="task_channel_team_name_public_unique",
            ),
            models.UniqueConstraint(
                fields=["team", "created_by"],
                condition=models.Q(channel_type="personal", deleted=False),
                name="task_channel_team_user_personal_unique",
            ),
        ]

    def __str__(self):
        return f"#{self.name}"


class ChannelMembership(TeamScopedRootMixin):
    # nosemgrep: prefer-uuid7-django-pk -- UUIDv4 matches existing task models.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    channel = models.ForeignKey("tasks.Channel", on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_channel_membership"
        constraints = [
            models.UniqueConstraint(fields=["channel", "user"], name="task_channel_membership_unique"),
        ]


@receiver(pre_delete, sender=Integration)
def clear_channel_repositories_on_github_integration_delete(
    sender: type[Integration], instance: Integration, **kwargs: Any
) -> None:
    # The SDK calls the integration hook itself. This receiver is for the deletes that do not use the SDK.
    if instance.kind != Integration.IntegrationKind.GITHUB or sdk_runs_hooks():
        return
    clear_channel_repositories_of_github_integration(instance.team_id, instance.id)


def clear_channel_repositories_of_github_integration(team_id: int, integration_id: int) -> None:
    affected = list(
        Channel.objects.for_team(team_id).filter(github_integration_id=integration_id).values_list("id", "repositories")
    )
    Channel.objects.for_team(team_id).filter(github_integration_id=integration_id).update(
        github_integration=None,
        repositories=[],
    )
    if not affected:
        return
    # One aggregate row, not one per Space: this path can touch every Space bound to the
    # integration, and the question it answers is "repos went to zero here", not which.
    from products.tasks.backend.repository_config_analytics import capture_repository_config_changed

    capture_repository_config_changed(
        team=Team.objects.get(id=team_id),
        user_id=None,
        subject="space",
        trigger="github_integration_disconnected",
        previous_repositories=[repo for _, repositories in affected for repo in (repositories or [])],
        repositories=[],
        previous_integration_id=integration_id,
        integration_id=None,
        affected_space_count=len(affected),
    )


SLACK_NOTIFIED_PR_URL_STATE_KEY = "slack_notified_pr_url"
SLACK_NOTIFIED_PR_OUTCOMES_STATE_KEY = "slack_notified_pr_outcomes"
PR_READY_EMAIL_QUEUED_AT_STATE_KEY = "pr_ready_email_queued_at"
PR_READY_EMAIL_SENT_AT_STATE_KEY = "pr_ready_email_sent_at"
PR_READY_EMAIL_PR_URL_STATE_KEY = "pr_ready_email_pr_url"


class TaskClientProvenance(models.TextChoices):
    POSTHOG_DESKTOP = "posthog_desktop", "PostHog Desktop"
    POSTHOG_MOBILE = "posthog_mobile", "PostHog Mobile"
    POSTHOG_WEB = "posthog_web", "PostHog Web"


def task_client_provenance_choices() -> list[tuple[str, str | Promise]]:
    # Callable so growing the enum doesn't generate a no-op migration.
    return list(TaskClientProvenance.choices)


class TaskClient(models.TextChoices):
    POSTHOG_DESKTOP = TaskClientProvenance.POSTHOG_DESKTOP.value, TaskClientProvenance.POSTHOG_DESKTOP.label
    POSTHOG_MOBILE = TaskClientProvenance.POSTHOG_MOBILE.value, TaskClientProvenance.POSTHOG_MOBILE.label
    POSTHOG_WEB = TaskClientProvenance.POSTHOG_WEB.value, TaskClientProvenance.POSTHOG_WEB.label
    SLACK = "slack", "Slack"


def task_client_choices() -> list[tuple[str, str | Promise]]:
    # Callable so growing the enum doesn't generate a no-op migration.
    return list(TaskClient.choices)


def task_origin_product_choices() -> list[tuple[str, str | Promise]]:
    # Callable so growing the enum doesn't generate a no-op migration.
    return list(Task.OriginProduct.choices)


def task_tags_from_state(state: Any) -> list[str]:
    """The tags a run shows, read from its state."""
    state = state if isinstance(state, dict) else {}
    # An explicit list on this run wins, even an empty one, so clearing tags hides inherited ones.
    for key in (TASK_RUN_TAGS_STATE_KEY, PRIOR_RUN_TAGS_STATE_KEY):
        tags = state.get(key)
        if isinstance(tags, list):
            return [tag for tag in tags if isinstance(tag, str)]
    return []


class Task(Taggable, DeletedMetaFields, models.Model):
    class Runtime(models.TextChoices):
        ACP = "acp", "ACP"
        PI = "pi", "Pi"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        IDLE = "idle", "Idle"
        DONE = "done", "Done"

    class StatusReason(models.TextChoices):
        TURN_CLOSED = "turn_closed", "Turn closed"
        USER_STOPPED = "user_stopped", "User stopped"
        PROVISION_FAILED = "provision_failed", "Provision failed"
        UNEXPECTED_FAILURE = "unexpected_failure", "Unexpected failure"
        TIMED_OUT = "timed_out", "Timed out"
        BUDGET_SPENT = "budget_spent", "Budget spent"
        CREDIT_SPENT = "credit_spent", "Credit spent"
        ACCESS_CHANGED = "access_changed", "Access changed"
        FINISHED = "finished", "Finished"
        CLOSED = "closed", "Closed"
        CANCELLED = "cancelled", "Cancelled"

    class OriginProduct(models.TextChoices):
        ONBOARDING = "onboarding", "Onboarding"
        ACCOUNT_AUDIT = "account_audit", "Account audit"
        ERROR_TRACKING = "error_tracking", "Error Tracking"
        EVAL_CLUSTERS = "eval_clusters", "Eval Clusters"
        USER_CREATED = "user_created", "User Created"
        SLACK = "slack", "Slack"
        SUPPORT_QUEUE = "support_queue", "Support Queue"
        SESSION_SUMMARIES = "session_summaries", "Session Summaries"
        POSTHOG_AI = "posthog_ai", "PostHog AI"
        EXPERIMENTS = "experiments", "Experiments"
        # Unlike the others (which indicate direct creation from that product, e.g. a "fix this error" button),
        # signal report tasks originate indirectly via signals from other products.
        SIGNAL_REPORT = "signal_report", "Signal Report"
        AUTORESEARCH = "autoresearch", "Autoresearch"
        # Headless Signals scout — proactively explores a project and emits signals.
        SIGNALS_SCOUT = "signals_scout", "Signals Scout"
        # Headless scan that pre-computes the "Suggested for this project" scout batch
        # (products/signals/backend/scout_harness/suggestions.py). Reserved: the origin is what
        # routes the run to the Signals OAuth app and its read-only posture.
        SIGNALS_SCOUT_SUGGESTIONS = "scout_suggestions", "Signals Scout Suggestions"
        # Conversations support reply pipeline — autonomous grounded draft replies.
        SUPPORT_REPLY = "support_reply", "Support Reply"
        # HogDesk — the internal support desk client. Tasks it creates from a
        # ticket's Code chat carry this origin (previously "support_queue", which
        # collided with the conversations support pipeline).
        HOGDESK = "hogdesk", "HogDesk"
        # ReviewHog PR reviewer — its sandbox steps (chunking/review/validation/dedup) spawn one task each.
        REVIEW_HOG = "review_hog", "ReviewHog"
        IMAGE_BUILDER = "image_builder", "Image Builder"
        # Runs of the retired legacy loops. Loops now run on workflows; kept for historical tasks.
        LOOP = "loop", "Loop"
        # "Create fix task" on the MCP analytics tool-quality failure drill-down.
        MCP_ANALYTICS = "mcp_analytics", "MCP Analytics"
        # Inbox scout-chat kickoffs ("Suggest a scout", fleet overview, recent signals),
        # minted server-side by products/signals so the origin proves the run is entitled
        # through the generally-available Inbox rather than PostHog Desktop.
        SIGNALS_CHAT = "signals_chat", "Signals Chat"
        TASK_ANALYSIS = "task_analysis", "Task Analysis"
        # A workflow's "Create AI task" action. Unattended; the run executes as the workflow's creator.
        WORKFLOW = "workflow", "Workflow"
        # The one-off task that sets a space up for a goal or a feature. Started by a person
        # from the create-space flow, so it is billed and timed like their own tasks.
        SPACE_SETUP = "space_setup", "Space Setup"
        # Business knowledge sandbox questions. Reserved: only the sandbox endpoint creates
        # these, and they stay internal so the normal task APIs never list them.
        BUSINESS_KNOWLEDGE = "business_knowledge", "Business Knowledge"
        # Metrics dashboard imports from a Grafana export or a screenshot. Reserved: only the
        # metrics import endpoint creates these, and they stay internal so the task APIs never list them.
        METRICS_IMPORT = "metrics_import", "Metrics Import"
        # Docs pull requests written by the knowledge writer. Reserved: only its intake creates these.
        KNOWLEDGE_WRITER = "knowledge_writer", "Knowledge Writer"
        CONTEXT_LAYER = "context_layer", "Context Layer"
        # Code analysis of a flag's branches, and the pull request that removes a stale flag. Reserved: only the
        # feature flag code analysis endpoints create these.
        FEATURE_FLAGS = "feature_flags", "Feature Flags"

    # Origins set only by server-side flows. The task write serializer rejects them from API callers.
    SERVER_ONLY_ORIGIN_PRODUCTS: frozenset[str] = frozenset(
        {
            OriginProduct.SPACE_SETUP,
            OriginProduct.IMAGE_BUILDER,
            OriginProduct.EXPERIMENTS,
            OriginProduct.SIGNALS_SCOUT,
            OriginProduct.SIGNALS_SCOUT_SUGGESTIONS,
            OriginProduct.SUPPORT_REPLY,
            # Only the autoresearch training loop creates these, in-process. Nothing legitimately
            # sets the origin from outside, so reserve it before anything starts depending on it.
            OriginProduct.AUTORESEARCH,
            # Routes the run's LLM traffic to the unbilled `onboarding` gateway product, so a
            # forged origin would be free model access. Only create_wizard_cloud_run sets it,
            # behind its own rate limits and daily cap.
            OriginProduct.ONBOARDING,
            OriginProduct.ACCOUNT_AUDIT,
            # Exempt from the Desktop code-access gate on run endpoints, so a forged origin
            # would bypass the waitlist. Only the signals scout-chat endpoint sets it.
            OriginProduct.SIGNALS_CHAT,
            # Attributes the task to a workflow, which the workflow_tasks endpoint proves
            # via its service JWT. A forged origin would fake that provenance.
            OriginProduct.WORKFLOW,
            # Maps to the mintable `review_hog` gateway product, so a forged origin would
            # mint an internally funded scoped token. Only ReviewHog's executor sets it.
            OriginProduct.REVIEW_HOG,
            OriginProduct.TASK_ANALYSIS,
            # Maps to the mintable `slack_app` gateway product. Only the Slack app's server flows set it.
            OriginProduct.SLACK,
            # Internal business-knowledge sandbox runs. Only that product's sandbox endpoint sets it.
            OriginProduct.BUSINESS_KNOWLEDGE,
            # Maps to the billed `posthog_ai` gateway product. Only the metrics dashboard import sets it.
            OriginProduct.METRICS_IMPORT,
            # Owns the docs repository branch it pushes to. Only the knowledge writer intake sets it.
            OriginProduct.KNOWLEDGE_WRITER,
            OriginProduct.CONTEXT_LAYER,
            # Only the feature flag code analysis endpoints set it, after their own repository check.
            OriginProduct.FEATURE_FLAGS,
        }
    )

    # nosemgrep: prefer-uuid7-django-pk -- TODO: migrate to uuid7 or clarify intent
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_index=False, related_name="+"
    )
    task_number = models.IntegerField(null=True, blank=True)
    title = models.CharField(max_length=255)
    title_manually_set = models.BooleanField(default=False)
    description = models.TextField()
    origin_product = models.CharField(max_length=20, choices=task_origin_product_choices)
    profile = models.CharField(max_length=64, null=True, blank=True)
    options = models.JSONField(null=True, blank=True)
    client_provenance = models.CharField(
        max_length=32,
        choices=task_client_provenance_choices,
        null=True,
        blank=True,
        editable=False,
    )
    last_client = models.CharField(
        max_length=32,
        choices=task_client_choices,
        null=True,
        blank=True,
        editable=False,
    )
    last_client_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Repository configuration
    github_integration = models.ForeignKey(
        "posthog.Integration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        limit_choices_to={"kind": "github"},
        help_text="GitHub integration for this task",
        related_name="+",
    )
    # Keep the selected personal installation as a preference for deterministic
    # authorship when a user has multiple GitHub installations. SET_NULL on
    # disconnect lets future runs fall back to resolving the user's current link.
    github_user_integration = models.ForeignKey(
        "posthog.UserIntegration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        limit_choices_to={"kind": "github"},
        help_text="User-scoped GitHub integration used for user-authored task runs",
        related_name="+",
    )
    # GitHub tasks keep `github_integration`. A task in any other provider's repository stores its
    # connection id here, so the provider comes from the integration kind. A plain id rather than a
    # foreign key, so a run reads an id of a deleted connection as unusable.
    repository_integration_id = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Source-control integration for a repository outside GitHub, such as a GitLab project",
    )

    repository = models.CharField(
        max_length=255, null=True, blank=True
    )  # Format is organization/repo, for example posthog/posthog-js
    repositories = ArrayField(
        models.CharField(max_length=255),
        default=list,
        db_default=[],
        blank=True,
        help_text="GitHub repositories available to this task",
    )

    # Channel this task was kicked off in. Legacy tasks (and tasks from non-channel
    # surfaces) stay NULL. SET_NULL so deleting a channel never deletes its tasks.
    channel = models.ForeignKey(
        "tasks.Channel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tasks",
        db_index=False,
    )

    # Workflow (hog flow) whose action created this task, if any. Plain UUID rather than an FK
    # because hog flows live in products.workflows, which tasks must not depend on.
    hog_flow_id = models.UUIDField(null=True, blank=True, db_index=False)

    # Caller-supplied idempotency key, unique per team when set, so a retried create (e.g. a
    # workflow engine redelivery) returns the existing task instead of making a second one.
    origin_key = models.CharField(max_length=128, null=True, blank=True)

    source_kind = models.CharField(max_length=32, null=True, blank=True)
    source_id = models.CharField(max_length=64, null=True, blank=True)
    idempotency_key = models.CharField(max_length=128, null=True, blank=True)

    status = models.CharField(max_length=16, choices=Status, default=Status.IDLE, null=True, blank=True)
    status_reason = models.CharField(max_length=32, choices=StatusReason, null=True, blank=True)
    status_detail = models.TextField(null=True, blank=True)
    status_changed_by = models.CharField(max_length=64, null=True, blank=True)
    head_branch = models.CharField(max_length=255, null=True, blank=True)
    pr_urls = ArrayField(models.CharField(max_length=512), default=list, db_default=[], blank=True)
    merged_pr_urls = ArrayField(models.CharField(max_length=512), default=list, db_default=[], blank=True)
    closed_pr_urls = ArrayField(models.CharField(max_length=512), default=list, db_default=[], blank=True)

    # DEPRECATED - do not use
    signal_report = models.ForeignKey(
        "signals.SignalReport",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="task",
        db_index=False,
    )

    json_schema = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="JSON schema for the task. This is used to validate the output of the task.",
    )

    internal = models.BooleanField(
        default=False,
        help_text="If true, this task is for internal use and should not be exposed to end users.",
    )

    archived = models.BooleanField(
        default=False,
        help_text=(
            "If true, the task is hidden from default list responses. Used by PostHog Desktop clients "
            "to share archive state across desktop and mobile."
        ),
    )
    archived_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # Distinct from `updated_at` (the row's last write): this moves when something happens
    # in the task, so a run can stream for hours without touching `updated_at` yet still sort
    # to the top. Nullable only for rows written outside the ORM; the Django default stamps
    # every other path.
    last_activity_at = models.DateTimeField(default=django_timezone.now, null=True, blank=True)
    ci_prompt = models.TextField(
        blank=True,
        null=True,
        help_text="Custom prompt for CI fixes. If blank, a default prompt will be used.",
    )

    # Conversation-level state shared across the task's runs (each resume/follow-up
    # is a fresh TaskRun), e.g. which PRs have been announced to the Slack thread.
    state = models.JSONField(default=dict, null=True, blank=True)

    runtime = models.CharField(
        max_length=10,
        choices=Runtime,
        default=Runtime.ACP,
        db_default=Runtime.ACP,
        help_text="Agent protocol/harness driving this task's runs.",
    )

    class Meta:
        db_table = "posthog_task"
        managed = True
        indexes = [
            models.Index(fields=["signal_report"], name="posthog_task_signal_report_idx"),
            # The default task list pins `team`, `deleted`, `internal` and `archived` before it
            # sorts, so the partial indexes below avoid scanning deleted rows and put both boolean
            # filters ahead of the sort keys. The broad indexes remain for callers that leave
            # either boolean unconstrained while still needing the results in timestamp order.
            models.Index(
                fields=["team", "internal", "archived", "-created_at", "-id"],
                condition=models.Q(deleted=False),
                name="posthog_task_team_live_crt_idx",
            ),
            models.Index(fields=["team", "-created_at", "-id"], name="posthog_task_team_created_idx"),
            models.Index(fields=["team", "created_by", "-created_at", "-id"], name="posthog_task_team_creator_idx"),
            # Single-column, so the SET_NULL cascades can seek them. The composite index
            # above leads with `team`, so a filter on `created_by` alone cannot use it.
            models.Index(fields=["created_by"], name="posthog_task_creator_idx"),
            models.Index(fields=["github_user_integration"], name="posthog_task_gh_user_int_idx"),
            models.Index(fields=["channel", "-created_at"], name="posthog_task_channel_feed_idx"),
            models.Index(
                fields=["team", "internal", "archived", "-last_activity_at", "-id"],
                condition=models.Q(deleted=False),
                name="posthog_task_team_live_act_idx",
            ),
            models.Index(fields=["team", "-last_activity_at", "-id"], name="posthog_task_team_activity_idx"),
            models.Index(fields=["channel", "-last_activity_at"], name="posthog_task_chan_activity_idx"),
            models.Index(fields=["hog_flow_id", "-created_at"], name="posthog_task_hog_flow_idx"),
            models.Index(
                fields=["source_kind", "source_id", "-created_at"],
                condition=models.Q(source_kind__isnull=False),
                name="posthog_task_source_idx",
            ),
            models.Index(
                fields=["status"],
                condition=models.Q(status__in=["queued", "running"]),
                name="posthog_task_live_status_idx",
            ),
            models.Index(
                fields=["head_branch"],
                condition=models.Q(head_branch__isnull=False),
                name="posthog_task_head_branch_idx",
            ),
            GinIndex(fields=["pr_urls"], name="posthog_task_pr_urls_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "origin_key"],
                condition=models.Q(origin_key__isnull=False),
                name="posthog_task_origin_key_uniq",
            ),
            models.UniqueConstraint(
                fields=["team", "idempotency_key"],
                condition=models.Q(idempotency_key__isnull=False),
                name="posthog_task_idempotency_key_uniq",
            ),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        is_new = self._state.adding

        if self.repository:
            parts = self.repository.split("/")
            # GitLab projects can sit in nested groups, such as group/subgroup/project.
            max_parts = None if self.repository_integration_id is not None else 2
            if len(parts) < 2 or (max_parts is not None and len(parts) > max_parts) or not all(parts):
                raise ValidationError({"repository": "Format for repository is organization/repo"})

            self.repository = self.repository.lower()

        if self.task_number is None:
            self._assign_task_number()

        if is_new and self.last_client is None:
            self.last_client = self.client_provenance or (
                TaskClient.SLACK if self.origin_product == Task.OriginProduct.SLACK else None
            )
            self.last_client_at = django_timezone.now() if self.last_client else None

        super().save(*args, **kwargs)

        if is_new:
            transaction.on_commit(self._track_task_created)

    @property
    def github_access_limit(self) -> GithubAccess | None:
        value = (self.options or {}).get("github_access")
        return GithubAccess(value) if value else None

    @staticmethod
    def is_user_origin(origin_product: str | None) -> bool:
        return not origin_product or origin_product in (
            Task.OriginProduct.USER_CREATED.value,
            Task.OriginProduct.IMAGE_BUILDER.value,
            Task.OriginProduct.SPACE_SETUP.value,
        )

    @property
    def stored_profile(self) -> TaskProfile | None:
        if not self.profile:
            return None
        try:
            return get_task_profile(self.profile)
        except TaskProfileError:
            logger.warning("task_profile_not_registered", task_id=str(self.id), profile=self.profile)
            return None

    @property
    def stored_source(self) -> TaskSource | None:
        if self.source_kind is not None and self.source_id is not None:
            if self.source_kind == SourceKind.SIGNAL_REPORT and self.signal_report_id is None:
                return None
            return TaskSource(kind=SourceKind(self.source_kind), id=self.source_id)
        if self.signal_report_id is not None:
            return TaskSource(kind=SourceKind.SIGNAL_REPORT, id=str(self.signal_report_id))
        if self.hog_flow_id is not None:
            return TaskSource(kind=SourceKind.HOG_FLOW, id=str(self.hog_flow_id))
        return None

    @property
    def signal_report_source_id(self) -> uuid.UUID | None:
        source = self.stored_source
        return uuid.UUID(source.id) if source is not None and source.kind == SourceKind.SIGNAL_REPORT else None

    @property
    def hog_flow_source_id(self) -> uuid.UUID | None:
        source = self.stored_source
        return uuid.UUID(source.id) if source is not None and source.kind == SourceKind.HOG_FLOW else None

    @property
    def stored_idempotency_key(self) -> str | None:
        return self.idempotency_key if self.idempotency_key is not None else self.origin_key

    def _resolves_pr_authorship_per_run(self) -> bool:
        profile = self.stored_profile
        if profile is None:
            return self.origin_product == Task.OriginProduct.POSTHOG_AI
        return profile.user_authorable_prs and profile.default_pr_authorship == PrAuthorship.BOT

    @staticmethod
    def mcp_agent_key_for(origin_product: str, profile: TaskProfile | None) -> MCPBuiltInAgentKey | None:
        if profile is not None:
            return cast("MCPBuiltInAgentKey | None", profile.mcp_agent)
        return MCP_BUILT_IN_AGENT_KEY_BY_ORIGIN.get(origin_product)

    @property
    def mcp_builtin_agent_key(self) -> MCPBuiltInAgentKey | None:
        expected_key = Task.mcp_agent_key_for(self.origin_product, self.stored_profile)
        marker = (self.state or {}).get(MCP_BUILT_IN_AGENT_STATE_KEY)
        return expected_key if marker == expected_key else None

    @property
    def mcp_credential_owner_id(self) -> int | None:
        """The person whose MCP Store grants this run may mount.

        Only meaningful on a stamped built-in agent task, so it reads through
        `mcp_builtin_agent_key` — an unstamped or untrusted origin can never
        borrow someone's grants. None means the run belongs to nobody, which
        limits it to the team-scoped grants members have lent to agents.
        """
        if self.mcp_builtin_agent_key is None:
            return None
        owner_id = (self.state or {}).get(MCP_CREDENTIAL_OWNER_STATE_KEY)
        return owner_id if isinstance(owner_id, int) else None

    @property
    def mcp_gateway_server_allowlist(self) -> list[str] | None:
        """Gateway server ids the run may mount, gating every grant regardless of scope.

        None (no snapshot) leaves mount resolution unfiltered — every non-scout task, and
        pre-snapshot rows. Once a snapshot exists, a malformed value fails closed to an empty
        allowlist: a scout whose selection is unreadable must not fall back to mounting every
        reachable grant. Reads through `mcp_builtin_agent_key` like the owner id: only a
        stamped agent task carries one.
        """
        if self.mcp_builtin_agent_key is None:
            return None
        ids = (self.state or {}).get(MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY)
        if ids is None:
            return None
        return [str(i) for i in ids] if isinstance(ids, list) else []

    @property
    def mcp_tool_allowlist(self) -> list[str] | None:
        """PostHog MCP tool names the run picked, stamped once at dispatch.

        None (no snapshot) means the run is not narrowed to a tool list. Once a snapshot
        exists, a malformed value fails closed to an empty list, so the run holds only what
        its caller always grants. Reads through `mcp_builtin_agent_key` like the gateway
        allowlist: only a stamped agent task carries one.
        """
        if self.mcp_builtin_agent_key is None:
            return None
        tools = (self.state or {}).get(MCP_TOOL_ALLOWLIST_STATE_KEY)
        if tools is None:
            return None
        if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
            return []
        return list(tools)

    @classmethod
    def scout_experiment_q(cls, *, relation: Literal["", "task"] = "") -> models.Q:
        prefix = {"": "", "task": "task__"}[relation]
        return models.Q(**{f"{prefix}origin_product": cls.OriginProduct.SIGNALS_SCOUT}) & (
            idempotency_key_startswith_q(SCOUT_TRIAL_ORIGIN_KEY_PREFIX, via=prefix)
            | idempotency_key_startswith_q(SCOUT_TRIAL_JUDGE_ORIGIN_KEY_PREFIX, via=prefix)
        )

    @property
    def is_scout_experiment(self) -> bool:
        return self.origin_product == self.OriginProduct.SIGNALS_SCOUT and (
            self.stored_idempotency_key or ""
        ).startswith((SCOUT_TRIAL_ORIGIN_KEY_PREFIX, SCOUT_TRIAL_JUDGE_ORIGIN_KEY_PREFIX))

    def capture_event(
        self, event: str, properties: dict | None = None, capture_fn: Callable[..., None] | None = None
    ) -> None:
        # capture_fn lets Celery callers pass a ph_scoped_capture client — the module-level
        # posthoganalytics.capture silently drops events in workers (see posthog.ph_client).
        try:
            distinct_id = (
                str(self.created_by.distinct_id) if self.created_by_id and self.created_by else str(self.team.uuid)
            )
            all_properties = {
                "task_id": str(self.id),
                "team_id": self.team_id,
                "title": self.title,
                "description": self.description[:500] if self.description else "",
                "origin_product": self.origin_product,
                "repository": self.repository,
                "repositories": self.repositories or ([self.repository] if self.repository else []),
            }
            if self.stored_idempotency_key:
                all_properties["origin_key"] = self.stored_idempotency_key
            if self.channel_id:
                all_properties["channel_id"] = str(self.channel_id)
            if self.signal_report_source_id:
                all_properties["signal_report_id"] = str(self.signal_report_source_id)
            if properties:
                all_properties.update(properties)
            if self.profile == "context_layer.dream" and event in {"task_created", "task_run_created"}:
                all_properties["$update_person_last_seen_at"] = False
            (capture_fn or posthoganalytics.capture)(
                distinct_id=distinct_id,
                event=event,
                properties=all_properties,
                groups=groups(team=self.team),
                send_feature_flags=event not in {"task_created", "task_run_created"},
            )
        except Exception as e:
            logger.warning("task.capture_event_failed", analytics_event=event, error=str(e))

    def _track_task_created(self) -> None:
        self.capture_event(
            "task_created",
            {"has_json_schema": self.json_schema is not None},
        )

    @staticmethod
    def generate_team_prefix(team_name: str) -> str:
        clean_name = "".join(c for c in team_name if c.isalnum())
        uppercase_letters = [c for c in clean_name if c.isupper()]
        if len(uppercase_letters) >= 3:
            return "".join(uppercase_letters[:3])
        return clean_name[:3].upper() if clean_name else "TSK"

    @property
    def slug(self) -> str:
        if self.task_number is None:
            return ""
        prefix = self.generate_team_prefix(self.team.name)
        return f"{prefix}-{self.task_number}"

    @property
    def status_label(self) -> str | None:
        if self.status is None:
            return None
        label = self.get_status_display()
        if self.status_reason in (None, Task.StatusReason.TURN_CLOSED):
            return label
        return f"{label} ({self.get_status_reason_display().lower()})"

    @property
    def latest_run(self) -> Optional["TaskRun"]:
        runs = [run for run in self.runs.all() if run.team_id == self.team_id]
        if runs:
            return max(runs, key=lambda r: (r.created_at, r.id))
        return None

    def _assign_task_number(self) -> None:
        max_task_number = Task.objects.filter(team=self.team).aggregate(models.Max("task_number"))["task_number__max"]
        self.task_number = (max_task_number if max_task_number is not None else -1) + 1

    @property
    def ownership_version(self) -> str | None:
        return OwnershipVersion.of(self)

    def _apply_ai_run_defaults(self, state: dict, acting_user_id: int | None) -> None:
        """Fill the run state's AI runtime selection from the acting user's / team's
        default preferences when the caller pinned none.

        A partially pinned selection (either `runtime_adapter` or `model` present) is
        treated as explicit and left untouched — overwriting half a pin would replace a
        value the caller chose. Internal tasks (custom-prompt infra agents) and
        Pi-runtime tasks keep their pinned behavior and never inherit preferences — the
        defaults describe the claude/codex ACP harness, which a Pi run doesn't use. An
        explicitly set `reasoning_effort` survives injection; the default triple's effort
        only fills a gap.
        """
        profile = self.stored_profile
        inherits = profile.inherit_user_defaults if profile is not None else not self.internal
        if not inherits or self.runtime == Task.Runtime.PI:
            return

        from products.tasks.backend.logic.services.ai_run_defaults import (  # noqa: PLC0415 — breaks the circular import with ai_run_defaults, which imports this module
            apply_ai_run_defaults,
        )
        from products.tasks.backend.temporal.process_task.utils import (  # noqa: PLC0415 — keeps temporalio off the import path (matches _build_task)
            RuntimeAdapter,
            apply_runtime_adapter_run_state,
            clamp_initial_permission_mode,
        )

        resolved = apply_ai_run_defaults(state, self.team_id, acting_user_id or self.created_by_id)
        if resolved is None:
            # Nothing resolved here, but the mode may still be paired with a runtime the
            # serializer never saw together: the facade materializes the default into the
            # state before this runs (warm matching resolves early), and with no adapter
            # at all the run launches on the sandbox fallback, which reads an unset
            # adapter as claude. Clamp against that effective adapter so a mode named in
            # the other runtime's vocabulary can't persist against a run that won't
            # honor it. For an explicitly pinned adapter the serializer already paired
            # the two, so this is a no-op.
            effective_adapter = state.get("runtime_adapter") or RuntimeAdapter.CLAUDE.value
            permission_mode = clamp_initial_permission_mode(
                effective_adapter, state.get("initial_permission_mode") or None
            )
            if permission_mode:
                state["initial_permission_mode"] = permission_mode
            return

        permission_mode = apply_runtime_adapter_run_state(
            state,
            resolved.runtime_adapter,
            initial_permission_mode=state.get("initial_permission_mode") or None,
        )
        if permission_mode:
            state["initial_permission_mode"] = permission_mode
        state["ai_defaults_source"] = resolved.source

    def live_cloud_run_ids(self, exclude_run_id: uuid.UUID | None = None) -> list[uuid.UUID]:
        unfinished = self.runs.filter(
            team_id=self.team_id,
            environment=TaskRun.Environment.CLOUD,
            status__in=[TaskRun.Status.QUEUED, TaskRun.Status.IN_PROGRESS],
        )
        if exclude_run_id is not None:
            unfinished = unfinished.exclude(id=exclude_run_id)
        return [
            run_id
            for run_id, state in unfinished.values_list("id", "state")
            if not (state or {}).get("cancel_requested_at")
            and (not (state or {}).get("await_user_message") or (state or {}).get("warm_activation_started"))
        ]

    def refuse_run_beside_live_run(self, *, source: str, exclude_run_id: uuid.UUID | None = None) -> None:
        live_run_ids = self.live_cloud_run_ids(exclude_run_id)
        if live_run_ids:
            observe_task_run_refused_beside_live_run(profile=self.profile or "none", source=source)
            logger.info(
                "task_run_refused_beside_live_run",
                task_id=str(self.id),
                team_id=self.team_id,
                live_run_ids=[str(run_id) for run_id in live_run_ids],
                source=source,
            )
            raise TaskRunAlreadyLiveError()

    def observe_run_started_beside_live_runs(self, task_run: "TaskRun") -> None:
        live_run_ids = self.live_cloud_run_ids(exclude_run_id=task_run.id)
        if live_run_ids:
            execute_after_commit(lambda: log_run_started_beside_live_run(task_run, live_run_ids))

    def uses_self_driving_billing(self, mode: str) -> bool:
        if mode != "background":
            return False
        if self.origin_product == self.OriginProduct.SIGNALS_SCOUT:
            return not self.is_scout_experiment
        if self.origin_product != self.OriginProduct.SIGNAL_REPORT:
            return False
        if self.internal or self.signal_report_source_id is None:
            return True
        from products.signals.backend.task_run_artefacts import (
            is_report_implementation_task,  # noqa: PLC0415 -- Signals models depend on Tasks
        )

        return is_report_implementation_task(
            team_id=self.team_id, report_id=str(self.signal_report_source_id), task_id=str(self.id)
        )

    def create_run(
        self,
        environment: Optional["TaskRun.Environment"] = None,
        mode: str = "background",
        extra_state: dict | None = None,
        branch: str | None = None,
        acting_user_id: int | None = None,
        scheduled_at: datetime | None = None,
        startup_requested_at: datetime | None = None,
        subscription_owner_id: int | None = None,
        spend_signal_id: str | None = None,
        implementation_spend_kind: str | None = None,
        started_by_run_id: str | None = None,
        _trial_admission: "TaskTrialAdmission | None | Literal[False]" = False,
    ) -> "TaskRun":
        startup_requested_at = startup_requested_at or django_timezone.now()
        if scheduled_at is not None and django_timezone.is_naive(scheduled_at):
            raise ValueError("scheduled_at must be timezone-aware")
        if scheduled_at is not None:
            startup_requested_at = max(startup_requested_at, scheduled_at)

        expected_created_by_id = self.created_by_id
        expected_ownership_version = self.ownership_version
        from products.signals.backend.facade.trial import (
            prepare_task_trial,  # noqa: PLC0415 -- Signals models depend on Tasks
        )

        effective_environment = environment or TaskRun.Environment.CLOUD
        uses_self_driving_billing = self.uses_self_driving_billing(mode)
        trial_admission = (
            (
                prepare_task_trial(
                    team=self.team, origin=self.origin_product, report_id=self.signal_report_source_id, mode=mode
                )
                if _trial_admission is False
                else _trial_admission
            )
            if effective_environment == TaskRun.Environment.CLOUD and uses_self_driving_billing
            else None
        )
        dedicated_stream = (extra_state or {}).get("use_dedicated_stream")
        if dedicated_stream is None:
            dedicated_stream = dedicated_stream_configured()
        from products.tasks.backend.task_done import check_wake

        with transaction.atomic():
            if trial_admission is not None:
                trial_admission.lock_report(self.signal_report_source_id)
            task = (
                Task.objects.select_for_update(of=("self",))
                .select_related("created_by", "team")
                .get(id=self.id, team_id=self.team_id)
            )
            if task.created_by_id != expected_created_by_id or task.ownership_version != expected_ownership_version:
                raise TaskOwnershipChangedError("Task ownership changed before the run was created")
            check_wake(task, source="create_run")

            if (
                effective_environment == TaskRun.Environment.CLOUD
                and task.origin_product not in Task.OriginProduct.values
            ):
                raise InvalidTaskOriginError(
                    "This task uses an unsupported origin. Start it locally or create a new task to run it in the cloud."
                )
            if effective_environment == TaskRun.Environment.CLOUD and scheduled_at is None:
                task.refuse_run_beside_live_run(source="create_run")

            state: dict = {} if task.runtime == Task.Runtime.PI else {"mode": mode}
            if extra_state:
                state.update({k: v for k, v in extra_state.items() if k != "mode"})
            state["startup_requested_at"] = startup_requested_at.isoformat()
            state.setdefault("repositories", task.repositories or ([task.repository] if task.repository else []))
            carry_config_snapshot = (
                task.origin_product in (Task.OriginProduct.WORKFLOW, Task.OriginProduct.KNOWLEDGE_WRITER)
                and "config_snapshot" not in state
            )
            if state.get("sandbox_template") is None:
                # A null is "no choice", the same as an absent key, so it must not block the carry.
                state.pop("sandbox_template", None)
            carry_sandbox_template = "sandbox_template" not in state
            if not carry_sandbox_template:
                from products.tasks.backend.logic.services.sandbox import parse_requested_sandbox_template

                # Unknown and VM templates are refused here, before the run row exists.
                parse_requested_sandbox_template(state["sandbox_template"])
            previous_state: dict = {}
            if carry_config_snapshot or carry_sandbox_template:
                # Only the newest run's state; ``latest_run`` would load every run of the task.
                previous_state = (
                    task.runs.filter(team_id=task.team_id)
                    .order_by("-created_at", "-id")
                    .values_list("state", flat=True)
                    .first()
                    or {}
                )
            # A workflow task's later runs must keep the connector allowlist selected by the workflow.
            if carry_config_snapshot and previous_state.get("config_snapshot"):
                state["config_snapshot"] = previous_state["config_snapshot"]
            # Later runs keep the image the task was first provisioned with.
            if carry_sandbox_template and previous_state.get("sandbox_template"):
                state["sandbox_template"] = previous_state["sandbox_template"]
            elif carry_sandbox_template and (stored_profile := task.stored_profile) is not None:
                state["sandbox_template"] = stored_profile.sandbox_templates[0]
            if task.origin_product == Task.OriginProduct.KNOWLEDGE_WRITER:
                state["include_live_context"] = False
            if task._resolves_pr_authorship_per_run() and "pr_authorship_mode" not in state:
                from products.tasks.backend.temporal.process_task.utils import (
                    PrAuthorshipMode,
                    resolve_user_github_integration_for_task,
                    user_github_integration_is_usable,
                )

                state["pr_authorship_mode"] = (
                    PrAuthorshipMode.USER.value
                    if user_github_integration_is_usable(
                        resolve_user_github_integration_for_task(task, allow_refresh=False)
                    )
                    else PrAuthorshipMode.BOT.value
                )
            if started_by_run_id is not None:
                starting_run = (
                    TaskRun.objects.filter(id=started_by_run_id, team_id=task.team_id).select_related("task").first()
                )
                if starting_run is None or not starting_run.shares_access_with(task, state):
                    raise RunAccessMismatchError(
                        "A run started from a sandbox must use the same repositories and GitHub or GitLab "
                        "connection as the run that starts it, and the connection must be older than that run. "
                        "Its sandbox environment and custom image must be the same ones or none."
                    )
            # Every run creation flows through here, so this is where team/user default AI run
            # preferences apply when the caller didn't pin a runtime selection.
            task._apply_ai_run_defaults(state, acting_user_id)
            model_access = resolve_model_access(state)
            if model_access.adapter is not None:
                state[f"{model_access.adapter}_subscription_user_id"] = (
                    subscription_owner_id or acting_user_id or task.created_by_id
                )
            OwnershipVersion.copy_to_run(task, state)

            # Both conditions withhold the stamp, so a caller can only cost itself the mint.
            # `internal` marks a pipeline-created task, whose reruns and resumes carry no stage
            # and would otherwise land on the wider interactive cap.
            interactive_stage = INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN.get(task.origin_product)
            if interactive_stage and not state.get("ai_stage") and not task.internal:
                if task.origin_product != Task.OriginProduct.SIGNAL_REPORT or task.signal_report_source_id:
                    state["ai_stage"] = interactive_stage
            internal_stage = INTERNAL_SIGNALS_AI_STAGE_BY_ORIGIN.get(task.origin_product)
            if internal_stage and not state.get("ai_stage") and task.internal:
                state["ai_stage"] = internal_stage

            if task.origin_product in (Task.OriginProduct.SIGNAL_REPORT, Task.OriginProduct.SIGNALS_SCOUT):
                state.pop("billing_product", None)
                if not uses_self_driving_billing:
                    state["billing_product"] = "posthog_ai"
                elif task.origin_product == Task.OriginProduct.SIGNAL_REPORT and state.get("ai_stage") in {
                    None,
                    "inbox",
                }:
                    state["ai_stage"] = "implementation"
            elif task.origin_product == Task.OriginProduct.SLACK:
                state["billing_product"] = "posthog_ai"

            if (
                effective_environment == TaskRun.Environment.CLOUD
                and task.origin_product in (Task.OriginProduct.SIGNAL_REPORT, Task.OriginProduct.SIGNALS_SCOUT)
                and state.get("billing_product") != "posthog_ai"
            ):
                # A new automated run has no usage yet, including when provisioning fails.
                # Gateway fallback marks coverage incomplete before any agent can start.
                state.setdefault("unprocessed_request_ids", [])
                state.setdefault("token_cost", {})

            resume_from_run_id = (extra_state or {}).get("resume_from_run_id")
            if resume_from_run_id is not None:
                resume_source = TaskRun.objects.filter(id=resume_from_run_id, task_id=task.id).only("state").first()
                if resume_source is None or not resume_source.matches_task_ownership(task):
                    raise TaskOwnershipChangedError("The resume source belongs to a previous task owner")
                if not resume_source.supports_github_api_resume(reserve_successor=True):
                    raise TaskGitHubApiResumeError()
                if "analytics_query_context" in (resume_source.state or {}):
                    state["analytics_query_context"] = resume_source.state["analytics_query_context"]
                if resume_source.task_summary:
                    state.setdefault(PRIOR_RUN_SUMMARY_STATE_KEY, resume_source.task_summary)
                if resume_source.task_tags:
                    state.setdefault(PRIOR_RUN_TAGS_STATE_KEY, resume_source.task_tags)

            # Pin the stream-routing decision once so every reader/writer agrees for this run's life.
            state.setdefault("use_dedicated_stream", dedicated_stream)
            state.setdefault("stream_presence_gated", is_task_run_stream_presence_gated(task.origin_product))
            # Pi tasks are forced onto the agent-proxy read leg, which serves Redis only —
            # no durable backlog — so they must keep the full live window.
            state.setdefault(
                "stream_thin_tail",
                task.runtime != Task.Runtime.PI and is_task_run_stream_thin_tail(task.origin_product),
            )
            is_resume = bool(resume_from_run_id)
            has_pending = _has_pending_user_input(extra_state or {})
            stamp_pending_user_message_id(state)
            run_id = uuid.uuid4()
            state.pop("self_driving_funding", None)
            if trial_admission is not None:
                state["self_driving_funding"] = trial_admission.bind(
                    origin=task.origin_product,
                    stage=state.get("ai_stage") or "implementation",
                    report_id=task.signal_report_source_id,
                    task_runtime=task.runtime,
                    model_access=model_access.kind,
                )
            task_run = TaskRun.objects.create(
                id=run_id,
                task=task,
                team=task.team,
                status=TaskRun.Status.NOT_STARTED if scheduled_at is not None else TaskRun.Status.QUEUED,
                queued_at=None if scheduled_at is not None else django_timezone.now(),
                scheduled_at=scheduled_at,
                **({"environment": environment} if environment else {}),
                state=state,
                branch=branch,
            )
            if (
                task.origin_product == Task.OriginProduct.SIGNAL_REPORT
                and effective_environment == TaskRun.Environment.CLOUD
                and (task.signal_report_source_id or state.get("ai_stage") == "custom_agent")
                and state.get("billing_product") != "posthog_ai"
            ):
                from products.signals.backend.facade.spend import (  # noqa: PLC0415 — avoids the task-model import cycle
                    register_report_task_spend,
                )

                register_report_task_spend(
                    team_id=task.team_id,
                    run_id=str(task_run.id),
                    report_id=str(task.signal_report_source_id) if task.signal_report_source_id else None,
                    stage=state.get("ai_stage"),
                    signal_id=spend_signal_id,
                    implementation_kind=implementation_spend_kind,
                )

            def emit_created_events() -> None:
                task_run.publish_stream_state_event()
                observe_task_run_created(task_run)
                task.capture_event(
                    "task_run_created",
                    {
                        "run_id": str(task_run.id),
                        "mode": mode,
                        "environment": task_run.environment,
                        # The bare `environment` property gets clobbered by the analytics client's
                        # deployment-environment super-property, so ship the run's local/cloud value
                        # under an unclobbered name too — as TaskRun.capture_event already does.
                        "run_environment": task_run.environment,
                        "is_resume": is_resume,
                        "started_by_agent_sandbox": "agent_parent_task_id" in (state or {}),
                        "has_pending_message": has_pending,
                        "startup_requested_at": startup_requested_at.isoformat(),
                        "startup_run_created_at": task_run.created_at.isoformat(),
                        "startup_scheduled_at": scheduled_at.isoformat() if scheduled_at else None,
                        # NULL when the caller pinned nothing and the run takes the Tasks default.
                        "model": state.get("model"),
                        "runtime_adapter": state.get("runtime_adapter"),
                        "reasoning_effort": state.get("reasoning_effort"),
                        # Read after commit, so a Slack thread mapping saved in the same transaction is visible.
                        "slack_session_id": task_run._slack_session_id(),
                    },
                )

            execute_after_commit(emit_created_events)
            return task_run

    @property
    def slack_notified_pr_url(self) -> str | None:
        """PR URL last announced to this task's Slack thread, if any."""
        return (self.state or {}).get(SLACK_NOTIFIED_PR_URL_STATE_KEY)

    @classmethod
    def mutate_state_atomic(
        cls,
        task_id: str | uuid.UUID,
        mutator: Callable[[dict[str, Any]], None],
        *,
        team_id: int | None = None,
    ) -> dict[str, Any]:
        """Apply a state mutation while holding a row lock on the task.

        Several writers share the task's state bag, so a locked read keeps one writer from
        clobbering the keys of another. Skips the save when the mutator changes nothing. Raises
        ``Task.DoesNotExist`` when the task is missing.
        """
        with transaction.atomic():
            # NO KEY UPDATE does not wait on the KEY SHARE lock that every task run write takes on this row.
            tasks = cls.objects.select_for_update(no_key=True).only("id", "state")
            locked_task = (tasks.filter(team_id=team_id) if team_id is not None else tasks).get(id=task_id)
            current = locked_task.state or {}
            # A deep copy, so a mutator that edits a nested value in place still differs from ``current``.
            state = copy.deepcopy(current)
            mutator(state)
            if state != current:
                locked_task.state = state
                locked_task.save(update_fields=["state", "updated_at"])
            return state

    def mark_slack_pr_notified(self, pr_url: str) -> None:
        """Record ``pr_url`` as the PR announced to the task's Slack thread."""

        def _mutate(state: dict[str, Any]) -> None:
            state[SLACK_NOTIFIED_PR_URL_STATE_KEY] = pr_url

        self.state = Task.mutate_state_atomic(self.id, _mutate)

    def claim_slack_pr_closed_notification(self, pr_url: str, *, merged: bool) -> bool:
        """Record that the task's Slack thread is told ``pr_url`` merged or closed, and say whether to post.

        Each outcome posts once per PR, so a PR closed, reopened, and then merged still gets its
        merged card. Returns False when the thread never announced ``pr_url``, a newer PR replaced
        it, or this outcome is already announced. Row-locked so a redelivered webhook cannot post twice.
        """
        outcome = f"{'merged' if merged else 'closed'}:{pr_url}"
        with transaction.atomic():
            task = Task.objects.select_for_update().only("id", "state").get(id=self.id)
            state = dict(task.state or {})
            notified = state.get(SLACK_NOTIFIED_PR_OUTCOMES_STATE_KEY)
            notified = notified if isinstance(notified, list) else []
            if state.get(SLACK_NOTIFIED_PR_URL_STATE_KEY) != pr_url or outcome in notified:
                return False
            state[SLACK_NOTIFIED_PR_OUTCOMES_STATE_KEY] = [*notified, outcome]
            task.state = state
            task.save(update_fields=["state", "updated_at"])
        self.state = state
        return True

    @property
    def pr_ready_email_sent_at(self) -> str | None:
        return (self.state or {}).get(PR_READY_EMAIL_SENT_AT_STATE_KEY)

    def mark_pr_ready_email_queued(self, pr_url: str, *, queued_at: datetime | None = None) -> bool:
        """Record that this task's PR-ready email task was queued, preserving other state keys."""
        queued = False

        def _mutate(state: dict[str, Any]) -> None:
            nonlocal queued
            if state.get(PR_READY_EMAIL_QUEUED_AT_STATE_KEY) or state.get(PR_READY_EMAIL_SENT_AT_STATE_KEY):
                return
            state[PR_READY_EMAIL_QUEUED_AT_STATE_KEY] = (queued_at or django_timezone.now()).isoformat()
            state[PR_READY_EMAIL_PR_URL_STATE_KEY] = pr_url
            queued = True

        self.state = Task.mutate_state_atomic(self.id, _mutate)
        return queued

    def mark_pr_ready_email_sent(self, pr_url: str, *, sent_at: datetime | None = None) -> None:
        """Record confirmed PR-ready email delivery, preserving other state keys."""

        def _mutate(state: dict[str, Any]) -> None:
            state[PR_READY_EMAIL_SENT_AT_STATE_KEY] = (sent_at or django_timezone.now()).isoformat()
            state[PR_READY_EMAIL_PR_URL_STATE_KEY] = pr_url

        self.state = Task.mutate_state_atomic(self.id, _mutate)

    def soft_delete(self, capture_fn: Callable[..., None] | None = None):
        deleted_at = django_timezone.now()
        with transaction.atomic():
            scheduled_run_ids = list(
                TaskRun.objects.select_for_update()
                .filter(
                    task_id=self.id,
                    scheduled_at__isnull=False,
                    status__in=[TaskRun.Status.NOT_STARTED, TaskRun.Status.QUEUED],
                )
                .values_list("id", flat=True)
            )
            if scheduled_run_ids:
                TaskWorkflowDispatch.objects.unscoped().filter(
                    task_run_id__in=scheduled_run_ids,
                    status__in=[TaskWorkflowDispatch.Status.PENDING, TaskWorkflowDispatch.Status.CLAIMED],
                ).update(
                    status=TaskWorkflowDispatch.Status.DEAD,
                    last_error="Task deleted before the scheduled run started",
                    claimed_by="",
                    lease_expires_at=None,
                    updated_at=deleted_at,
                )
                TaskRun.objects.filter(id__in=scheduled_run_ids).update(
                    status=TaskRun.Status.CANCELLED,
                    completed_at=deleted_at,
                    error_message="This scheduled run was canceled because the task was deleted.",
                    updated_at=deleted_at,
                )
                from products.tasks.backend.task_run_sync import sync_task_statuses_on_commit

                sync_task_statuses_on_commit([self.id])
            self.deleted = True
            self.deleted_at = deleted_at
            self.save(update_fields=["deleted", "deleted_at", "updated_at"])
        self.capture_event(
            "task_deleted",
            {"duration_seconds": round((deleted_at - self.created_at).total_seconds(), 1)},
            capture_fn=capture_fn,
        )

    def soft_delete_if_unclaimed_prewarm(self, task_run: "TaskRun") -> bool:
        deleted_at = django_timezone.now()
        updated = Task.objects.filter(
            pk=self.pk,
            deleted=False,
            title="",
            description="",
            runs__id=task_run.id,
            runs__state__prewarmed=True,
            runs__state__await_user_message=True,
        ).update(deleted=True, deleted_at=deleted_at, updated_at=deleted_at)
        if not updated:
            return False
        self.deleted = True
        self.deleted_at = deleted_at
        self.updated_at = deleted_at
        self.capture_event(
            "task_deleted", {"duration_seconds": round((deleted_at - self.created_at).total_seconds(), 1)}
        )
        return True

    def delete(self, *args, **kwargs):
        raise Exception("Cannot hard delete Task. Use soft_delete() instead.")

    @staticmethod
    def _github_resolution_allowed(origin_product: str, *, has_repository: bool) -> bool:
        # Repo-less tokens are unscoped. Scouts are listed so their read-only token keeps refreshing.
        if origin_product in (Task.OriginProduct.ACCOUNT_AUDIT, Task.OriginProduct.AUTORESEARCH):
            return False
        return has_repository or origin_product in (
            Task.OriginProduct.USER_CREATED,
            Task.OriginProduct.SLACK,
            Task.OriginProduct.POSTHOG_AI,
            Task.OriginProduct.IMAGE_BUILDER,
            Task.OriginProduct.SIGNALS_SCOUT,
        )

    @staticmethod
    def attaches_github(
        origin_product: str,
        profile: TaskProfile | None,
        *,
        has_repository: bool,
        github_access: GithubAccess | None = None,
    ) -> bool:
        if github_access == GithubAccess.NONE:
            return False
        if profile is None:
            return Task._github_resolution_allowed(origin_product, has_repository=has_repository)
        if profile.github_resolution == GithubResolution.WITH_REPOSITORY:
            return has_repository
        return profile.github_resolution == GithubResolution.ALWAYS

    @staticmethod
    def _build_task(
        *,
        team: Team,
        title: str,
        description: str,
        origin_product: "Task.OriginProduct",
        user_id: int,
        title_manually_set: bool = False,
        repository: str | None = None,
        repositories: list[str] | None = None,
        channel: Channel | None = None,
        slack_thread_context: Optional["SlackThreadContext"] = None,
        slack_thread_url: str | None = None,
        branch: str | None = None,
        signal_report_id: str | None = None,
        hog_flow_id: uuid.UUID | None = None,
        origin_key: str | None = None,
        source: TaskSource | None = None,
        ai_stage: str | None = None,
        ai_agent_name: str | None = None,
        sandbox_environment_id: str | None = None,
        internal: bool = False,
        output_schema: type[BaseModel] | dict | None = None,
        interaction_origin: str | None = None,
        runtime: str = "acp",
        runtime_adapter: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        initial_permission_mode: str | None = None,
        sandbox_template: str | None = None,
        sandbox_resources: "SandboxResources | None" = None,
        sandbox_timeout_seconds: int | None = None,
        inactivity_timeout_seconds: int | None = None,
        wizard_config: dict | None = None,
        wizard_head_branch: str | None = None,
        self_driving_head_branch: str | None = None,
        stack_base_branch: str | None = None,
        github_access_repositories: list[str] | None = None,
        pending_user_message: str | None = None,
        custom_image_builder_id: str | None = None,
        custom_image_id: str | None = None,
        mcp_builtin_agent_key: MCPBuiltInAgentKey | None = None,
        client_provenance: TaskClientProvenance | None = None,
        mcp_credential_owner_id: int | None = None,
        mcp_gateway_server_ids: list[str] | None = None,
        mcp_tool_allowlist: list[str] | None = None,
        profile: TaskProfile,
        github_access: GithubAccess | None = None,
    ) -> tuple["Task", dict[str, Any]]:
        """Prepare an unsaved Task and the initial run's `extra_state`.

        Shared by `create_and_run` (which then creates and dispatches the run) and
        `create_without_run` (which discards the run state). One path keeps the
        GitHub-integration resolution and authorship logic from drifting between them.
        """
        created_by = User.objects.get(id=user_id)

        # One repo set for the whole path: `repositories` is what provisioning clones and what
        # snapshot reuse is keyed on, `repository` the singular column older readers still use.
        # Callers may send either, so resolve them into agreement here rather than leaving each
        # creation path to patch the row afterwards.
        resolved_repositories = [
            repository_name.lower() for repository_name in (repositories or ([repository] if repository else []))
        ]
        repository = resolved_repositories[0] if resolved_repositories else None

        from products.tasks.backend.logic.services.sandbox import (
            is_public_sandbox_repo,
            parse_requested_sandbox_template,
        )

        # Validated before the Task row exists, so a bad template leaves nothing behind.
        requested_template = (
            parse_requested_sandbox_template(sandbox_template) if sandbox_template is not None else None
        )
        from products.tasks.backend.temporal.process_task.utils import (
            PrAuthorshipMode,
            RunSource,
            apply_runtime_adapter_run_state,
            is_user_authorable,
            resolve_user_github_integration_for_task,
            user_github_integration_is_usable,
        )

        github_resolution_allowed = Task.attaches_github(
            origin_product, profile, has_repository=bool(repository), github_access=github_access
        )
        github_integration = None
        if github_resolution_allowed:
            github_integration = next(
                (
                    row
                    for row in IntegrationManager.github.oauth.list(team.id)
                    if row.errors != ERROR_TOKEN_REFRESH_FAILED
                    and INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY not in row.config
                ),
                None,
            )
        github_integration_id = github_integration.id if github_integration is not None else None
        github_user_integration = None
        task_stub = Task(
            team=team,
            origin_product=origin_product,
            client_provenance=client_provenance,
            created_by=created_by,
            repository=repository,
            github_integration_id=github_integration_id,
            runtime=runtime,
        )
        user_authorable = is_user_authorable(origin_product, profile)
        authorship_mode = PrAuthorshipMode.USER if user_authorable else PrAuthorshipMode.BOT
        if not github_resolution_allowed:
            pass
        elif authorship_mode == PrAuthorshipMode.USER:
            user_github_integration = resolve_user_github_integration_for_task(
                task_stub,
                repository=repository,
                allow_refresh=True,
            )
            if user_github_integration_is_usable(user_github_integration):
                github_user_integration = user_github_integration.integration if user_github_integration else None
        elif authorship_mode == PrAuthorshipMode.BOT and github_integration is None:
            # If BOT starts a task, provides a repo, but there's no team GitHub Integration,
            # then use the user_id BOT provided and get user's GitHub Integration instead
            user_github_integration = resolve_user_github_integration_for_task(
                task_stub,
                repository=repository,
                allow_refresh=True,
            )
            if user_github_integration is not None:
                github_user_integration = user_github_integration.integration

        if not github_integration and github_user_integration is None:
            # Every entry is cloned, so a private second repository fails the run just as surely
            # as a private first one.
            private_repositories = [name for name in resolved_repositories if not is_public_sandbox_repo(name)]
            if private_repositories:
                raise ValueError(f"Team {team.id} does not have a GitHub integration")

        sandbox_env = None
        if sandbox_environment_id is not None:
            sandbox_env = SandboxEnvironment.get_accessible_for_task(
                environment_id=sandbox_environment_id,
                team_id=team.id,
                task_created_by_id=user_id,
            )
            if sandbox_env is None:
                raise ValueError(f"Invalid sandbox_environment_id: {sandbox_environment_id}")

        expected_agent_key = Task.mcp_agent_key_for(origin_product, profile)
        if mcp_builtin_agent_key is not None and mcp_builtin_agent_key != expected_agent_key:
            raise ValueError(f"Agent key {mcp_builtin_agent_key!r} does not match task origin {origin_product!r}")
        mcp_builtin_agent_key = expected_agent_key

        initial_state: dict[str, Any] = {}
        if mcp_builtin_agent_key:
            initial_state[MCP_BUILT_IN_AGENT_STATE_KEY] = mcp_builtin_agent_key
            # Only ever recorded alongside the agent marker: without one there is no agent
            # run to delegate to, and a stray owner id must not be able to ride on a task.
            if mcp_credential_owner_id is not None:
                initial_state[MCP_CREDENTIAL_OWNER_STATE_KEY] = mcp_credential_owner_id
            if mcp_gateway_server_ids is not None:
                initial_state[MCP_GATEWAY_SERVER_ALLOWLIST_STATE_KEY] = [str(i) for i in mcp_gateway_server_ids]
            if mcp_tool_allowlist is not None:
                initial_state[MCP_TOOL_ALLOWLIST_STATE_KEY] = sorted(set(mcp_tool_allowlist))

        task = Task(
            team=team,
            title=title,
            title_manually_set=title_manually_set,
            description=description,
            origin_product=origin_product,
            profile=profile.key,
            client_provenance=client_provenance,
            created_by=created_by,
            github_integration_id=github_integration_id,
            github_user_integration=github_user_integration,
            repository=repository,
            repositories=resolved_repositories,
            channel=channel,
            internal=internal,
            runtime=runtime,
            json_schema=resolve_schema(output_schema) if output_schema else None,
            state=initial_state,
            hog_flow_id=hog_flow_id,
            origin_key=origin_key,
            source_kind=source.kind.value if source is not None else None,
            source_id=source.id if source is not None else None,
            idempotency_key=origin_key,
            head_branch=wizard_head_branch or self_driving_head_branch or None,
            **({"signal_report_id": signal_report_id} if signal_report_id else {}),
        )

        extra_state: dict[str, Any] = {}
        if slack_thread_url:
            extra_state["slack_thread_url"] = slack_thread_url
        if slack_thread_context:
            # Reply context controls presentation and MCP response shapes. It must stay
            # separate from interaction_origin, which controls credential resolution.
            extra_state["slack_reply_context"] = True
        if interaction_origin:
            extra_state["interaction_origin"] = interaction_origin
        elif slack_thread_context:
            extra_state["interaction_origin"] = "slack"
        if origin_product == Task.OriginProduct.SIGNAL_REPORT:
            extra_state["run_source"] = RunSource.SIGNAL_REPORT.value
            extra_state["pr_authorship_mode"] = PrAuthorshipMode.BOT.value
        elif user_authorable:
            extra_state["pr_authorship_mode"] = (
                PrAuthorshipMode.USER.value if github_user_integration is not None else PrAuthorshipMode.BOT.value
            )

        if sandbox_env is not None:
            extra_state["sandbox_environment_id"] = str(sandbox_env.id)

        # Per-run custom base image (Modal VM runtime only); wins over the environment's image.
        if custom_image_id is not None:
            custom_image = SandboxCustomImage.get_accessible_for_task(
                image_id=custom_image_id, team_id=team.id, task_created_by_id=user_id
            )
            if custom_image is None or not custom_image.is_ready:
                raise ValueError(f"Invalid custom_image_id: {custom_image_id}")
            extra_state["custom_image_id"] = str(custom_image.id)

        if branch:
            extra_state["pr_base_branch"] = branch

        if model:
            extra_state["model"] = model

        # `runtime_adapter` selects the harness (claude | codex) and the agent server derives
        # the provider from it, so a pinned model must ship with its matching runtime. Codex runs
        # default permission mode to `auto` so a headless run doesn't stall on a prompt.
        if runtime_adapter:
            extra_state["runtime_adapter"] = runtime_adapter
        initial_permission_mode = apply_runtime_adapter_run_state(
            extra_state, runtime_adapter, initial_permission_mode=initial_permission_mode
        )
        if reasoning_effort:
            extra_state["reasoning_effort"] = reasoning_effort

        # Codex-only: the OpenAI service tier the run's turns request. Carried in run state rather
        # than a column because, like `fast_mode`, it is a per-run routing choice and not part of
        # the task's identity.
        if service_tier:
            extra_state["service_tier"] = service_tier

        # Forwarded to the in-sandbox agent and lifted onto its $ai_generation traces as an
        # `ai_stage` property (see TaskProcessingContext / agent-server configureEnvironment).
        if ai_stage:
            extra_state["ai_stage"] = ai_stage

        # The team-scoped name of the agent this run executes. `ai_stage` is a fleet-wide tag with
        # bounded cardinality, so callers that run team-authored agents cannot name them there.
        if ai_agent_name:
            extra_state["ai_agent_name"] = ai_agent_name

        if initial_permission_mode:
            extra_state["initial_permission_mode"] = initial_permission_mode

        if requested_template is not None:
            extra_state["sandbox_template"] = requested_template.value

        # Optional per-task sandbox compute/timeout overrides. Read back into
        # SandboxConfig at provision time (see TaskProcessingContext); unset
        # fields keep the SandboxConfig defaults.
        if sandbox_resources is not None:
            if sandbox_resources.cpu_cores is not None:
                extra_state["sandbox_cpu_cores"] = sandbox_resources.cpu_cores
            if sandbox_resources.memory_gb is not None:
                extra_state["sandbox_memory_gb"] = sandbox_resources.memory_gb
        if sandbox_timeout_seconds is not None:
            extra_state["sandbox_ttl_seconds"] = sandbox_timeout_seconds

        # Optional per-task inactivity timeout override (seconds). Read back via
        # TaskProcessingContext.inactivity_timeout(); unset falls back to the
        # origin-aware default.
        if inactivity_timeout_seconds is not None:
            extra_state["inactivity_timeout_seconds"] = inactivity_timeout_seconds

        # Marks this as a cloud setup-wizard run: the workflow runs the wizard in the sandbox before
        # the agent (see run_wizard activity / TaskProcessingContext.wizard_config).
        if wizard_config is not None:
            extra_state["wizard_config"] = wizard_config
            # The agent-server self-delivers pending_user_message the moment it boots. With
            # overlap-clone-boot the server launches during provisioning, so that first turn
            # ("commit the wizard's changes, open a PR") runs before run_wizard has touched the
            # repo, finds nothing to commit, and consumes the prompt — the run then idles forever.
            # Wizard runs must boot the agent only after the wizard step.
            extra_state["overlap_clone_boot_enabled"] = False

        # Server-generated head branch the agent is instructed to push to, so the GitHub PR
        # webhook can bind the opened PR back to this run (webhooks.find_task_run). Kept out of
        # TaskRun.branch, which means "branch to check out at provisioning" — not "branch the
        # agent will create".
        if wizard_head_branch:
            extra_state["wizard_head_branch"] = wizard_head_branch

        # Same server-generated-branch pattern for signals implementation runs: the stamped value
        # is the only caller-unwritable end of the run->PR link, so the self-driving review
        # carve-out matches a PR's GitHub-attested head ref against it (find_signal_implementation_run)
        # instead of trusting the API-writable output.pr_url.
        if self_driving_head_branch:
            extra_state["self_driving_head_branch"] = self_driving_head_branch

        # A stacked run checks out the head branch of the pull request it builds on. That branch
        # heads an open PR, so without this marker the launch would protect that PR's base instead
        # and let the run push into the lower layer.
        if stack_base_branch:
            extra_state["stack_base_branch"] = stack_base_branch

        # Repositories the run's GitHub token covers, kept apart from `repositories` because that
        # list also decides what provisioning clones. Credential minting, refresh, and resume read it.
        if github_access_repositories and resolved_repositories:
            extra_state["github_access_repositories"] = list(
                dict.fromkeys([*resolved_repositories, *(name.lower() for name in github_access_repositories)])
            )

        # The first message handed to the agent once its server is ready (forward_pending_user_message
        # reads it from run state). Without it a background run boots the agent idle — it never gets a
        # prompt and just sits there while relay_sandbox_events waits for events that never come.
        if pending_user_message:
            extra_state["pending_user_message"] = pending_user_message

        # Builder sessions must run on the exact VM base that custom images layer on.
        if custom_image_builder_id:
            extra_state["custom_image_builder_id"] = custom_image_builder_id
            extra_state["use_modal_vm_sandbox"] = True

        return task, extra_state

    @staticmethod
    def create_without_run(
        *,
        team: Team,
        title: str,
        description: str,
        user_id: int,
        profile: TaskProfile,
        repository: str | None = None,
        repositories: list[str] | None = None,
        channel: Channel | None = None,
        slack_thread_context: Optional["SlackThreadContext"] = None,
        slack_thread_url: str | None = None,
        branch: str | None = None,
        signal_report_id: str | None = None,
        sandbox_environment_id: str | None = None,
        output_schema: type[BaseModel] | dict | None = None,
        interaction_origin: str | None = None,
        model: str | None = None,
        initial_permission_mode: str | None = None,
        mcp_builtin_agent_key: MCPBuiltInAgentKey | None = None,
        client_provenance: TaskClientProvenance | None = None,
        mcp_credential_owner_id: int | None = None,
        mcp_gateway_server_ids: list[str] | None = None,
        options: TaskRunOptions | None = None,
        source: TaskSource | None = None,
    ) -> "Task":
        """Create the Task row without an initial run or workflow.

        For callers that own run creation themselves — e.g. the sandbox warm path
        (`products/tasks/backend/logic/services/warm.py`), which creates the first run with its
        own state. The run `extra_state` assembled by `_build_task` is discarded here.
        """
        origin = resolve_task_origin(profile=profile)
        columns = apply_task_source(source, signal_report_id=signal_report_id, hog_flow_id=None)
        check_task_source(profile=profile, source=columns.source)
        runtime = profile.runtimes[0]
        validate_run_options(profile, options)
        if options is not None:
            settings = apply_run_options(
                options,
                RunSettings(
                    repository=repository,
                    repositories=repositories,
                    output_schema=output_schema,
                    mcp_gateway_server_ids=mcp_gateway_server_ids,
                ),
                creates_run=False,
            )
            if options.runtime is not None:
                runtime = settings.runtime
            repositories = settings.repositories
            output_schema = settings.output_schema
            mcp_gateway_server_ids = settings.mcp_gateway_server_ids
        task, _ = Task._build_task(
            team=team,
            title=title,
            description=description,
            origin_product=cast("Task.OriginProduct", origin.origin_product),
            profile=profile,
            user_id=user_id,
            repository=repository,
            repositories=repositories,
            channel=channel,
            slack_thread_context=slack_thread_context,
            slack_thread_url=slack_thread_url,
            branch=branch,
            signal_report_id=columns.signal_report_id,
            hog_flow_id=columns.hog_flow_id,
            source=columns.source,
            sandbox_environment_id=sandbox_environment_id,
            internal=origin.internal,
            output_schema=output_schema,
            interaction_origin=interaction_origin,
            runtime=runtime,
            model=model,
            initial_permission_mode=initial_permission_mode,
            mcp_builtin_agent_key=mcp_builtin_agent_key,
            client_provenance=client_provenance,
            mcp_credential_owner_id=mcp_credential_owner_id,
            mcp_gateway_server_ids=mcp_gateway_server_ids,
            github_access=options.github_access if options is not None else None,
        )
        if options is not None:
            task.options = run_options_record(options)
        task.save()
        return task

    @staticmethod
    def create_and_run(
        *,
        team: Team,
        title: str,
        description: str,
        user_id: int,
        profile: TaskProfile,
        title_manually_set: bool = False,
        repository: str | None = None,  # Format: "organization/repository", e.g. "posthog/posthog-js"
        repositories: list[str] | None = None,
        channel: Channel | None = None,
        create_pr: bool = True,
        mode: str = "background",
        slack_thread_context: Optional["SlackThreadContext"] = None,
        slack_thread_url: str | None = None,
        start_workflow: bool = True,
        posthog_mcp_scopes: PosthogMcpScopes = "full",
        branch: str | None = None,
        signal_report_id: str | None = None,
        spend_signal_id: str | None = None,
        implementation_spend_kind: str | None = None,
        hog_flow_id: uuid.UUID | None = None,
        continue_admitted_pipeline: bool = False,
        origin_key: str | None = None,
        extra_run_state: dict[str, Any] | None = None,
        sandbox_environment_id: str | None = None,
        client_provenance: TaskClientProvenance | None = None,
        output_schema: type[BaseModel] | dict | None = None,
        interaction_origin: str | None = None,
        runtime: str | None = None,
        runtime_adapter: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        initial_permission_mode: str | None = None,
        sandbox_template: str | None = None,
        sandbox_resources: "SandboxResources | None" = None,
        sandbox_timeout_seconds: int | None = None,
        inactivity_timeout_seconds: int | None = None,
        ai_stage: str | None = None,
        ai_agent_name: str | None = None,
        wizard_config: dict | None = None,
        wizard_head_branch: str | None = None,
        self_driving_head_branch: str | None = None,
        stack_base_branch: str | None = None,
        github_access_repositories: list[str] | None = None,
        pending_user_message: str | None = None,
        workflow_id_prefix: str | None = None,
        scheduled_at: datetime | None = None,
        custom_image_builder_id: str | None = None,
        custom_image_id: str | None = None,
        github_read_access: bool = False,
        github_token_scope: Literal["read", "push"] | None = None,
        mcp_builtin_agent_key: MCPBuiltInAgentKey | None = None,
        mcp_credential_owner_id: int | None = None,
        mcp_gateway_server_ids: list[str] | None = None,
        mcp_tool_allowlist: list[str] | None = None,
        before_task_create: Callable[[], None] | None = None,
        before_task_dispatch: Callable[[uuid.UUID], dict[str, JsonValue] | None] | None = None,
        options: TaskRunOptions | None = None,
        source: TaskSource | None = None,
    ) -> "Task":
        startup_requested_at = django_timezone.now()
        from products.tasks.backend.logic.services.workflow_dispatch import (
            WorkflowDispatchOptions,
            enqueue_or_start_workflow,
        )
        from products.tasks.backend.temporal.client import _normalize_slack_context

        # extra_run_state overwrites the derived run state below, so the template it carries is
        # the one provisioning reads. Route it through the same validation as the parameter; a
        # null is "no choice", as on later runs, and must not replace the parameter.
        if extra_run_state and "sandbox_template" in extra_run_state:
            extra_run_state = dict(extra_run_state)
            carried_template = extra_run_state.pop("sandbox_template")
            if carried_template is not None:
                sandbox_template = carried_template

        origin = resolve_task_origin(profile=profile)
        origin_product = cast("Task.OriginProduct", origin.origin_product)
        internal = origin.internal
        columns = apply_task_source(source, signal_report_id=signal_report_id, hog_flow_id=hog_flow_id)
        signal_report_id = columns.signal_report_id
        hog_flow_id = columns.hog_flow_id
        check_task_source(profile=profile, source=columns.source)
        validate_run_options(profile, options)
        if options is not None:
            settings = apply_run_options(
                options,
                RunSettings(
                    runtime=runtime or Task.Runtime.ACP.value,
                    runtime_adapter=runtime_adapter,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    repository=repository,
                    repositories=repositories,
                    branch=branch,
                    sandbox_template=sandbox_template,
                    output_schema=output_schema,
                    inactivity_timeout_seconds=inactivity_timeout_seconds,
                    github_read_access=github_read_access,
                    posthog_mcp_scopes=posthog_mcp_scopes,
                    initial_permission_mode=initial_permission_mode,
                    mcp_gateway_server_ids=mcp_gateway_server_ids,
                    extra_run_state=extra_run_state,
                ),
            )
            if options.runtime is not None:
                runtime = settings.runtime
            runtime_adapter = settings.runtime_adapter
            model = settings.model
            reasoning_effort = settings.reasoning_effort
            repositories = settings.repositories
            branch = settings.branch
            sandbox_template = settings.sandbox_template
            output_schema = settings.output_schema
            inactivity_timeout_seconds = settings.inactivity_timeout_seconds
            github_read_access = settings.github_read_access
            posthog_mcp_scopes = settings.posthog_mcp_scopes
            initial_permission_mode = settings.initial_permission_mode
            mcp_gateway_server_ids = settings.mcp_gateway_server_ids
            extra_run_state = settings.extra_run_state
        if runtime is None:
            runtime = profile.runtimes[0]
        task, extra_state = Task._build_task(
            team=team,
            title=title,
            description=description,
            origin_product=origin_product,
            profile=profile,
            user_id=user_id,
            title_manually_set=title_manually_set,
            repository=repository,
            repositories=repositories,
            channel=channel,
            slack_thread_context=slack_thread_context,
            slack_thread_url=slack_thread_url,
            branch=branch,
            signal_report_id=signal_report_id,
            hog_flow_id=hog_flow_id,
            origin_key=origin_key,
            source=columns.source,
            sandbox_environment_id=sandbox_environment_id,
            internal=internal,
            client_provenance=client_provenance,
            output_schema=output_schema,
            interaction_origin=interaction_origin,
            runtime=runtime,
            runtime_adapter=runtime_adapter,
            model=model,
            reasoning_effort=reasoning_effort,
            service_tier=service_tier,
            initial_permission_mode=initial_permission_mode,
            sandbox_template=sandbox_template,
            sandbox_resources=sandbox_resources,
            sandbox_timeout_seconds=sandbox_timeout_seconds,
            inactivity_timeout_seconds=inactivity_timeout_seconds,
            ai_stage=ai_stage,
            ai_agent_name=ai_agent_name,
            wizard_config=wizard_config,
            wizard_head_branch=wizard_head_branch,
            self_driving_head_branch=self_driving_head_branch,
            stack_base_branch=stack_base_branch,
            github_access_repositories=github_access_repositories,
            pending_user_message=pending_user_message,
            custom_image_builder_id=custom_image_builder_id,
            custom_image_id=custom_image_id,
            mcp_builtin_agent_key=mcp_builtin_agent_key,
            mcp_credential_owner_id=mcp_credential_owner_id,
            mcp_gateway_server_ids=mcp_gateway_server_ids,
            mcp_tool_allowlist=mcp_tool_allowlist,
            github_access=options.github_access if options is not None else None,
        )
        if options is not None:
            task.options = run_options_record(options)

        run_extra_state = dict(extra_state or {})
        # Caller-supplied run state (e.g. a workflow action's config_snapshot) wins over the
        # derived defaults, matching how loop fires assemble their run state by hand.
        if extra_run_state:
            run_extra_state.update(extra_run_state)
        if github_read_access:
            # Read by TaskProcessingContext.github_read_access: provisioning injects a read-only
            # GitHub token instead of taking the full credential path. It holds for the whole run
            # whether or not the run clones, so a repo-pinned caller that asks for read access
            # gets a checkout it can read and never write capability it did not ask for.
            run_extra_state["github_read_access"] = True
        if github_token_scope is not None:
            run_extra_state["github_token_scope"] = github_token_scope
        # Persist everything the dispatch needs alongside the row, in the same INSERT, so a
        # reconciler can re-dispatch faithfully if the workflow start is ever lost.
        run_extra_state["pending_dispatch"] = {
            "create_pr": create_pr,
            "posthog_mcp_scopes": posthog_mcp_scopes,
            "user_id": user_id,
            "slack_thread_context": _normalize_slack_context(slack_thread_context),
            "workflow_id_prefix": workflow_id_prefix,
        }
        if run_extra_state.get("use_dedicated_stream") is None:
            run_extra_state["use_dedicated_stream"] = dedicated_stream_configured()

        from products.signals.backend.facade.trial import (
            prepare_task_trial,  # noqa: PLC0415 -- Signals depends on Tasks
        )

        trial_admission = prepare_task_trial(
            team=task.team,
            origin=task.origin_product,
            report_id=task.signal_report_source_id,
            mode=mode if task.uses_self_driving_billing(mode) else "interactive",
            continue_admitted_pipeline=continue_admitted_pipeline,
        )
        with transaction.atomic():
            # Preparation can call GitHub, so admission locks must wait until it completes.
            if before_task_create is not None:
                before_task_create()
            task.save()
            task_run = task.create_run(
                mode=mode,
                extra_state=run_extra_state or None,
                branch=branch,
                acting_user_id=user_id,
                scheduled_at=scheduled_at,
                startup_requested_at=startup_requested_at,
                spend_signal_id=spend_signal_id,
                implementation_spend_kind=implementation_spend_kind,
                _trial_admission=trial_admission,
            )
            if before_task_dispatch is not None:
                initial_state = before_task_dispatch(task_run.id)
                if initial_state is not None:
                    task_run.state = {**task_run.state, **initial_state}
                    task_run.save(update_fields=["state", "updated_at"])

            if start_workflow and scheduled_at is None:
                # Defer the fire-and-forget workflow start until the creating transaction commits.
                # Otherwise, when create_and_run runs inside a transaction.atomic() block, the
                # workflow's first activity can read the TaskRun before its row is visible and fail.
                # on_commit runs the callback immediately in autocommit mode, so non-atomic callers
                # are unaffected. If the callback is lost (process recycled in the commit->callback
                # window, or an earlier on_commit hook raising), the run stays QUEUED — the periodic
                # reconciler re-dispatches it from the persisted pending_dispatch above.
                execute_after_commit(lambda: observe_task_run_dispatch_callback(task_run, phase="scheduled"))
                enqueue_or_start_workflow(
                    task_run,
                    options=WorkflowDispatchOptions(
                        user_id=user_id,
                        create_pr=create_pr,
                        slack_thread_context=_normalize_slack_context(slack_thread_context),
                        posthog_mcp_scopes=posthog_mcp_scopes,
                        workflow_id_prefix=workflow_id_prefix,
                    ),
                )

        return task


class TaskSession(TeamScopedRootMixin, UUIDModel):
    organization = models.ForeignKey(
        "posthog.Organization",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="task_sessions", db_index=False)
    object_storage_key = models.CharField(max_length=512, null=True, blank=True, unique=True)
    content_sha256 = models.CharField(max_length=64, null=True, blank=True)
    size = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_session"
        indexes = [
            models.Index(fields=["organization", "-updated_at"], name="task_session_org_updated_idx"),
            models.Index(fields=["team", "-updated_at"], name="task_session_team_updated_idx"),
            models.Index(fields=["task", "-updated_at"], name="task_session_task_updated_idx"),
        ]

    @classmethod
    def create_for_task(cls, task: Task) -> "TaskSession":
        return cls.objects.unscoped().create(
            organization_id=task.team.organization_id,
            team_id=task.team_id,
            task=task,
        )

    def tag_object(self) -> None:
        if self.object_storage_key is None:
            return
        try:
            object_storage.tag(
                self.object_storage_key,
                {
                    "data_class": "task_session",
                    "organization_id": str(self.organization_id),
                    "team_id": str(self.team_id),
                    "task_id": str(self.task_id),
                },
            )
        except Exception as error:
            logger.warning(
                "task_session.failed_to_tag_object",
                task_session_id=str(self.id),
                object_storage_key=self.object_storage_key,
                error=str(error),
            )


class TaskThreadMessage(TeamScopedRootMixin):
    """One message in a task's thread — the side conversation channel members have
    around a task. Human messages never reach the agent unless the task author
    forwards one (send_to_agent), which stamps the forwarded_* fields. Agent rows
    (``author_kind=AGENT``, no ``author``) are server-emitted announcements carrying
    a stable ``event`` key + ``payload`` — the same shape as ``ChannelFeedMessage`` —
    so clients can render them structurally and dedupe them against live
    session-derived views (e.g. ``turn_complete`` carries the run id)."""

    class AuthorKind(models.TextChoices):
        HUMAN = "human", "Human"
        SYSTEM = "system", "System"
        AGENT = "agent", "Agent"

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # db_constraint=False on the team/user FKs: adding an FK constraint to those hot tables
    # locks them and stalls deploys; Django still enforces the relation and on_delete at the
    # app level (see safe-django-migrations.md).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="thread_messages")
    author = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    author_kind = models.CharField(max_length=16, choices=AuthorKind, default=AuthorKind.HUMAN)
    # Stable event key + structured payload for non-human rows (empty for human
    # messages); `content` stays the rendered text so older clients degrade cleanly.
    event = models.CharField(max_length=64, blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)
    content = models.TextField()
    forwarded_to_agent_at = models.DateTimeField(null=True, blank=True)
    forwarded_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    forwarded_run = models.ForeignKey(
        "tasks.TaskRun", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_index=False
    )
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_thread_message"
        indexes = [
            models.Index(fields=["task", "created_at"], name="task_thread_msg_task_created"),
        ]

    def __str__(self):
        return f"Thread message {self.id} on task {self.task_id}"


class TaskThreadMessageMention(TeamScopedRootMixin):
    """One @-mention of a user inside a thread message, indexed at write time so the
    mentions feed is a single indexed query instead of a client-side scan of every
    channel's threads. ``created_at`` is copied from the message so listing never
    joins for ordering."""

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # db_constraint=False on the team/user FKs: adding an FK constraint to those hot tables
    # locks them and stalls deploys; Django still enforces the relation and on_delete at the
    # app level (see safe-django-migrations.md).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    message = models.ForeignKey(TaskThreadMessage, on_delete=models.CASCADE, related_name="mentions")
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+")
    mentioned_user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_thread_message_mention"
        constraints = [
            models.UniqueConstraint(fields=["message", "mentioned_user"], name="task_mention_message_user_unique")
        ]
        indexes = [models.Index(fields=["team", "mentioned_user", "created_at"], name="task_mention_team_user_created")]

    def __str__(self):
        return f"Mention of user {self.mentioned_user_id} in message {self.message_id}"


class TaskActivity(TeamScopedRootMixin):
    """One row per (user, task): the latest thing that happened on a task the user is
    involved in, plus whether they have seen it.

    Collapsing to one row per task is what makes "read" a property of the task rather
    than of a feed cursor, so opening the task from anywhere clears it. Rows are
    projected on write by ``products.tasks.backend.facade.api``.
    """

    class Kind(models.TextChoices):
        CREATED = "created", "Created"
        MENTION = "mention", "Mention"
        MESSAGE = "message", "Message"
        AWAITING_INPUT = "awaiting_input", "Awaiting input"
        COMPLETED = "completed", "Completed"

    # uuid7 rather than the uuid4 the sibling task models use: rows are insert-heavy and
    # read newest-first, so a time-ordered key keeps the index appends local and makes the
    # id a meaningful tiebreak when two rows share an activity_at.
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+")
    message = models.ForeignKey(
        TaskThreadMessage, on_delete=models.SET_NULL, null=True, blank=True, related_name="activity_rows"
    )
    kind = models.CharField(max_length=32, choices=Kind)
    activity_at = models.DateTimeField()
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "posthog_task_activity"
        constraints = [models.UniqueConstraint(fields=["team", "user", "task"], name="task_activity_user_task_unique")]
        indexes = [
            models.Index(fields=["team", "user", "activity_at", "id"], name="task_activity_feed_idx"),
            models.Index(
                fields=["team", "user"], condition=models.Q(read_at__isnull=True), name="task_activity_unread_idx"
            ),
        ]

    @classmethod
    def record(
        cls,
        *,
        team_id: int,
        user_id: int,
        task_id: uuid.UUID | str,
        kind: str,
        activity_at: datetime,
        message_id: uuid.UUID | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Record the latest activity on ``task_id`` for ``user_id``, newest-wins.

        A single upsert rather than read-modify-write: two messages landing on the same
        task concurrently would otherwise race and lose one. The ``WHERE`` on the conflict
        clause is what makes it newest-wins, so an out-of-order write (a retried Temporal
        activity, say) can't drag ``activity_at`` backwards.

        Activity the user caused themselves lands already-read — their own reply should
        never light up their own unread badge.
        """
        read_at = activity_at if actor_id is not None and actor_id == user_id else None
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO {cls._meta.db_table}
                       (id, team_id, user_id, task_id, message_id, kind, activity_at, read_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (team_id, user_id, task_id) DO UPDATE
                   SET message_id = EXCLUDED.message_id,
                       kind = EXCLUDED.kind,
                       activity_at = EXCLUDED.activity_at,
                       read_at = CASE
                           WHEN {cls._meta.db_table}.activity_at = EXCLUDED.activity_at
                           THEN {cls._meta.db_table}.read_at
                           ELSE EXCLUDED.read_at
                       END
                 WHERE {cls._meta.db_table}.activity_at <= EXCLUDED.activity_at
                """,
                [uuid7(), team_id, user_id, task_id, message_id, kind, activity_at, read_at],
            )


class TaskCommentActivity(TeamScopedRootMixin):
    class Kind(models.TextChoices):
        MENTION = "mention", "Mention"
        THREAD_REPLY = "thread_reply", "Thread reply"
        OWNED_ITEM_COMMENT = "owned_item_comment", "Owned item comment"

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    comment = models.ForeignKey(
        "posthog.Comment",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    root_comment = models.ForeignKey(
        "posthog.Comment",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    kind = models.CharField(max_length=32, choices=Kind)
    activity_at = models.DateTimeField()
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "posthog_task_comment_activity"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "user", "comment"],
                name="task_comment_activity_unique",
            )
        ]
        indexes = [
            models.Index(fields=["team", "user", "activity_at", "id"], name="task_comment_activity_feed"),
            models.Index(
                fields=["team", "user"],
                condition=models.Q(read_at__isnull=True),
                name="task_comment_activity_unread",
            ),
        ]

    @classmethod
    def record_many(
        cls,
        *,
        team_id: int,
        task_id: uuid.UUID | str | None,
        comment_id: uuid.UUID,
        root_comment_id: uuid.UUID,
        activity_at: datetime,
        recipients: dict[int, str],
    ) -> None:
        if not recipients:
            return
        values = []
        params: list[Any] = []
        for user_id, kind in recipients.items():
            values.append("(%s, %s, %s, %s, %s, %s, %s, %s, NULL)")
            params.extend([uuid7(), team_id, user_id, task_id, comment_id, root_comment_id, kind, activity_at])
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO {cls._meta.db_table}
                       (id, team_id, user_id, task_id, comment_id, root_comment_id, kind, activity_at, read_at)
                VALUES {", ".join(values)}
                ON CONFLICT (team_id, user_id, comment_id) DO UPDATE
                   SET task_id = EXCLUDED.task_id,
                       root_comment_id = EXCLUDED.root_comment_id,
                       kind = EXCLUDED.kind,
                       activity_at = EXCLUDED.activity_at,
                       read_at = CASE
                           WHEN {cls._meta.db_table}.activity_at <= EXCLUDED.activity_at
                                AND {cls._meta.db_table}.kind = EXCLUDED.kind
                           THEN {cls._meta.db_table}.read_at
                           ELSE NULL
                       END
                 WHERE {cls._meta.db_table}.activity_at <= EXCLUDED.activity_at
                """,
                params,
            )


class TaskPin(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+")
    pinned_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_pin"
        constraints = [models.UniqueConstraint(fields=["user", "task"], name="task_pin_user_task_unique")]
        indexes = [models.Index(fields=["user", "-pinned_at"], name="task_pin_user_pinned_idx")]


def bump_task_activity(*, team_id: int, task_id: uuid.UUID | str, at: datetime) -> None:
    """Move a task's activity clock forward to ``at``, newest-wins.

    A guarded ``UPDATE`` rather than a ``save()``: it must not drag ``updated_at`` along
    (that field answers when the task row was last edited), and the ``WHERE`` is what keeps
    a retried Temporal activity or a slow writer from pulling the clock backwards.
    """
    Task.objects.filter(team_id=team_id, id=task_id).filter(
        models.Q(last_activity_at__isnull=True) | models.Q(last_activity_at__lt=at)
    ).update(last_activity_at=at)


@receiver(post_save, sender=TaskThreadMessage)
def bump_task_activity_on_thread_message(sender, instance: "TaskThreadMessage", created: bool, **kwargs) -> None:
    if created:
        team_id, task_id, at = instance.team_id, instance.task_id, instance.created_at
        transaction.on_commit(lambda: bump_task_activity(team_id=team_id, task_id=task_id, at=at))


@receiver(post_save, sender=Task)
def project_task_created_activity(sender, instance: Task, created: bool, **kwargs) -> None:
    """Seed the creator's activity row. A signal rather than a facade call because tasks are
    created from several paths (API, loops, the sandbox warm path) and every one of them
    should show up in its creator's feed."""
    if created and instance.created_by_id is not None:
        TaskActivity.record(
            team_id=instance.team_id,
            user_id=instance.created_by_id,
            task_id=instance.id,
            kind=TaskActivity.Kind.CREATED,
            activity_at=instance.created_at,
            actor_id=instance.created_by_id,
        )


class ChannelFeedMessage(TeamScopedRootMixin):
    """A durable, team-visible announcement in a channel's feed — rendered alongside
    task cards as a "PostHog agent" system row (e.g. "Adam created this context").
    The channel feed is otherwise a task list, so these give channel lifecycle events
    a home without shoe-horning them into tasks. ``author`` is the user whose action
    produced the row (for "Adam …"); ``author_kind`` says who authored it."""

    class AuthorKind(models.TextChoices):
        HUMAN = "human", "Human"
        SYSTEM = "system", "System"
        AGENT = "agent", "Agent"

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # db_constraint=False on the team/user FKs: adding an FK constraint to those hot
    # tables locks them and stalls deploys; Django still enforces the relation and
    # on_delete at the app level (see safe-django-migrations.md).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="feed_messages")
    author = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    author_kind = models.CharField(max_length=16, choices=AuthorKind, default=AuthorKind.SYSTEM)
    # A stable event key the client maps to copy (e.g. "context_created"), plus a
    # structured payload (e.g. {"context_name": "mobile"}) so rendering survives renames.
    event = models.CharField(max_length=64)
    payload = models.JSONField(default=dict, blank=True)
    # Optional freeform fallback when there is no structured event.
    content = models.TextField(blank=True, default="")
    deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_channel_feed_message"
        indexes = [models.Index(fields=["channel", "created_at"], name="task_channel_feed_msg_created")]

    def __str__(self):
        return f"Feed message {self.id} on channel {self.channel_id}"


class ChannelInstructions(TeamScopedRootMixin):
    """A versioned markdown instructions blob (CONTEXT.md) attached to a channel.

    Each edit publishes a new row (incrementing ``version``, flipping the previous
    ``is_latest`` off) so history is preserved and auditable. A channel with no
    rows simply has no instructions yet — readers present that as a blank
    version 0."""

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="instruction_versions")

    # The markdown instructions describing the channel's context.
    content = models.TextField()

    version = models.PositiveIntegerField(default=1)
    is_latest = models.BooleanField(default=True)
    deleted = models.BooleanField(default=False)

    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_channel_instructions"
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "version"],
                condition=models.Q(deleted=False),
                name="unique_channel_instructions_version",
            ),
            models.UniqueConstraint(
                fields=["channel"],
                condition=models.Q(deleted=False, is_latest=True),
                name="unique_channel_instructions_latest",
            ),
        ]


class ChannelContextGeneration(TeamScopedRootMixin):
    """Tracks which Task is currently generating a channel's CONTEXT.md.

    Project-shared, per-channel marker so any user sees the in-progress state.
    ``task_id`` is a plain UUID (same app, but kept soft to match the canvas
    product's generation pointer). Cleared automatically when a new
    instructions version is published."""

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    channel = models.OneToOneField(Channel, on_delete=models.CASCADE, related_name="context_generation")

    task_id = models.UUIDField(null=True, blank=True)

    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_channel_context_generation"


class ChannelStar(TeamScopedRootMixin):
    """A user's star on a channel (the sidebar pin). Per-user, per-channel."""

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="stars")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)

    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_channel_star"
        constraints = [
            models.UniqueConstraint(fields=["channel", "user"], name="unique_channel_star_per_user"),
        ]


class TaskRun(models.Model):
    class Status(models.TextChoices):
        NOT_STARTED = "not_started", "Not Started"
        QUEUED = "queued", "Queued"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    class Environment(models.TextChoices):
        LOCAL = "local", "Local"
        CLOUD = "cloud", "Cloud"

    class AgentStatus(models.TextChoices):
        STARTING = "starting", "Starting"
        READY = "ready", "Ready"
        BUSY = "busy", "Busy"

    # nosemgrep: prefer-uuid7-django-pk -- TODO: migrate to uuid7 or clarify intent
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="runs")
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    # Copy of the parent task's origin_product, populated on creation and never changed.
    # It lets the per-minute monitoring gauges group by origin_product without joining
    # posthog_task on every run row. See `collect_task_run_state_metrics`.
    origin_product = models.CharField(
        max_length=20,
        choices=task_origin_product_choices,
        blank=True,
        default="",
        db_default="",
    )
    active_task_session = models.ForeignKey(
        TaskSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="active_runs",
    )

    branch = models.CharField(max_length=255, blank=True, null=True, help_text="Branch name for the run")

    environment = models.CharField(
        max_length=10,
        choices=Environment,
        default=Environment.CLOUD,
        help_text="Execution environment",
    )

    # Stage tracking
    stage = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Current stage for this run (e.g., 'research', 'plan', 'build')",
    )

    status = models.CharField(max_length=20, choices=Status, default=Status.NOT_STARTED)

    error_message = models.TextField(blank=True, null=True, help_text="Error message if execution failed")

    # This is a structured output of the run. This is used to store the PR URL, commit SHA, etc.
    output = models.JSONField(
        blank=True,
        null=True,
        help_text="Run output data (e.g., PR URL, commit SHA, etc.)",
    )

    # Artifact manifest describing files uploaded to S3 for this run.
    artifacts = models.JSONField(
        blank=True,
        default=list,
        help_text="List of artifacts uploaded to S3 for this run.",
    )

    # Store intermediate run state in this field. This is used to resume the run if it fails, or to provide context throughout the run.
    state = models.JSONField(
        default=dict,
        blank=True,
        help_text="Run state data for resuming or tracking execution state",
    )
    github_api_read_access = models.JSONField(null=True, editable=False)

    # Local url-based MCP servers imported from the creating client (PostHog Desktop),
    # merged into the sandbox agent server's --mcpServers at spawn. Encrypted because
    # header values carry credentials; never exposed through API responses.
    imported_mcp_servers = EncryptedJSONStringField(
        blank=True,
        null=True,
        default=None,
        help_text="Client-imported MCP server configs (type/name/url/headers) to make available in the sandbox",
    )

    relayed_mcp_servers = models.JSONField(
        blank=True,
        null=True,
        default=None,
        help_text="Names of desktop-only MCP servers the creating client relays into this run (docs/cloud-mcp-relay.md). Names only — configuration never crosses the wire.",
    )

    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # When the run last entered QUEUED. `created_at` can't stand in for it because
    # `prepare_for_cloud_resume` re-queues an existing run without resetting it, and
    # `updated_at` can't either because any unrelated write to a still-queued run would
    # move it. Null on rows queued before this field existed; readers fall back to
    # `created_at`, which is exact for a run that was only ever queued once.
    queued_at = models.DateTimeField(null=True, blank=True)
    # The requested start time for a deferred run. It remains populated after dispatch so the
    # actual queue/start timestamps can be compared with the requested time.
    scheduled_at = models.DateTimeField(null=True, blank=True)
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    agent_status = models.CharField(max_length=20, choices=AgentStatus, null=True, blank=True)

    class Meta:
        db_table = "posthog_task_run"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                models.F("team"),
                KeyTransform("repository", KeyTransform("agent_startup_success", "state")),
                KeyTransform("provider", KeyTransform("agent_startup_success", "state")),
                KeyTransform("runtime", KeyTransform("agent_startup_success", "state")),
                KeyTransform("started_at", KeyTransform("agent_startup_success", "state")).desc(),
                name="task_run_startup_success_idx",
                condition=models.Q(state__has_key="agent_startup_success"),
            ),
            GinIndex(
                OpClass(KeyTransform("verified_pr_urls", "state"), name="jsonb_path_ops"),
                name="task_run_verified_pr_urls_idx",
            ),
            GinIndex(
                OpClass(KeyTransform("head_branches", "output"), name="jsonb_path_ops"),
                name="task_run_head_branches_idx",
            ),
            models.Index(
                fields=["branch"],
                name="task_run_branch_idx",
                condition=models.Q(branch__isnull=False),
            ),
            # Partial functional index backing the per-PR-webhook lookup
            # `filter(output__pr_url=...)`. The equality lookup implies the key is
            # present, so the `IS NOT NULL` condition keeps the index off the many
            # runs without a PR URL (queued/in-progress/failed) while still serving
            # the query.
            models.Index(
                KeyTransform("pr_url", "output"),
                name="task_run_output_pr_url_idx",
                condition=models.Q(output__pr_url__isnull=False),
            ),
            # Same shape for the wizard-run webhook leg `filter(state__wizard_head_branch=...)`;
            # only wizard runs carry the key, so the index stays tiny.
            models.Index(
                KeyTransform("wizard_head_branch", "state"),
                name="task_run_wizard_branch_idx",
                condition=models.Q(state__wizard_head_branch__isnull=False),
            ),
            # Same shape again for the self-driving review carve-out lookup
            # `filter(state__self_driving_head_branch=...)`; only signals implementation runs
            # carry the key.
            models.Index(
                KeyTransform("self_driving_head_branch", "state"),
                name="task_run_sd_branch_idx",
                condition=models.Q(state__self_driving_head_branch__isnull=False),
            ),
            # Time-range scans over runs (default ordering, recent-runs lookups, and the
            # signals outcome-billing query that buckets PR runs into a period).
            models.Index(fields=["created_at"], name="task_run_created_at_idx"),
            # The same period scan, narrowed to runs that shipped a GitHub PR. A prefix match
            # cannot use `task_run_output_pr_url_idx`, so on `task_run_created_at_idx` alone
            # Postgres detoasts every run's `output` in the window to test it. Carrying the
            # test as the index predicate answers it from the index instead.
            models.Index(
                fields=["created_at"],
                name="task_run_github_pr_run_idx",
                condition=models.Q(output__pr_url__startswith=GITHUB_PR_URL_PREFIX),
            ),
            models.Index(fields=["task", "-created_at", "-id"], name="task_run_task_created_idx"),
            models.Index(
                fields=["team", "stage", "task"],
                name="task_run_team_stage_task_idx",
                condition=models.Q(stage__isnull=False),
            ),
            # Open statuses remain selective, so status leads the index for untimed gauges.
            models.Index(
                fields=["status", "environment", "origin_product"],
                name="task_run_status_env_origin_idx",
            ),
            models.Index(
                fields=["scheduled_at", "id"],
                name="task_run_scheduled_due_idx",
                condition=models.Q(status="not_started", environment="cloud", scheduled_at__isnull=False),
            ),
            # Terminal rows dominate over time, so the recency range must lead this partial index.
            models.Index(
                fields=["updated_at"],
                include=["status", "environment", "origin_product"],
                name="task_run_terminal_updated_idx",
                condition=models.Q(status__in=["completed", "failed", "cancelled"]),
            ),
            models.Index(
                fields=["origin_product"],
                name="task_run_warm_pool_idx",
                condition=models.Q(status__in=["queued", "in_progress"], state__await_user_message=True),
            ),
        ]

    def __str__(self):
        return f"Run for {self.task.title} - {self.get_status_display()}"

    def save(self, *args, **kwargs):
        # Mirror the parent task's origin_product onto the run once, at creation, so the
        # monitoring gauges can group by it locally.
        if self._state.adding and not self.origin_product and self.task_id:
            self.origin_product = self.task.origin_product
        super().save(*args, **kwargs)

    @property
    def task_summary(self) -> str | None:
        state = self.state if isinstance(self.state, dict) else {}
        for key in (TASK_RUN_SUMMARY_STATE_KEY, PRIOR_RUN_SUMMARY_STATE_KEY):
            summary = state.get(key)
            if isinstance(summary, str) and summary.strip():
                return summary.strip()
        return None

    @property
    def task_tags(self) -> list[str]:
        return task_tags_from_state(self.state)

    @property
    def mode(self) -> str:
        """Get the execution mode from state. Defaults to 'background'."""
        return (self.state or {}).get("mode", "background")

    def get_sandbox_environment(self) -> Optional["SandboxEnvironment"]:
        """Resolve the SandboxEnvironment for this run, scoped to team and respecting privacy.

        Private environments are only accessible if the task creator matches the
        environment creator. If either created_by is null, private environments
        are not accessible.
        """
        env_id = (self.state or {}).get("sandbox_environment_id")
        if not env_id:
            return None
        return SandboxEnvironment.get_accessible_for_task(
            environment_id=env_id,
            team_id=self.team_id,
            task_created_by_id=self.task.created_by_id,
        )

    def has_open_network(self) -> bool:
        environment = None
        if (self.state or {}).get("sandbox_environment_id"):
            environment = self.get_sandbox_environment()
            if environment is None:
                return False
        profile = self.task.stored_profile
        if profile is None and self.task.profile:
            return False
        if profile is not None and (environment is None or environment.internal):
            return profile.network.levels[0] == NetworkAccess.FULL
        if environment is None:
            return True
        return (
            environment.network_access_level == SandboxEnvironment.NetworkAccessLevel.FULL
            and environment.updated_at <= self.created_at
        )

    def shares_access_with(self, task: Task, state: dict) -> bool:
        own_state = self.state or {}
        for key in ("sandbox_environment_id", "custom_image_id"):
            if state.get(key) is not None and str(state[key]) != own_state.get(key):
                return False
        access = _repository_access(task, state)
        return access == _repository_access(self.task, own_state) and not _connected_after(
            self.team_id, access, self.created_at
        )

    def has_limited_github_access(self) -> bool:
        state = self.state or {}
        if (
            state.get("github_read_access") is True
            or state.get("github_token_scope") is not None
            or state.get("github_credential_source") == "caller_token"
        ):
            return True
        if self.task.github_access_limit not in (None, GithubAccess.WRITE):
            return True
        profile = self.task.stored_profile
        if profile is None:
            return bool(self.task.profile)
        return profile.github_access != GithubAccess.WRITE

    def has_limited_mcp_access(self) -> bool:
        profile = self.task.stored_profile
        state = self.state or {}
        if "config_snapshot" in state or state.get("mcp_exclude_tools"):
            return True
        if Task.mcp_agent_key_for(self.task.origin_product, profile) is not None:
            return True
        if profile is None:
            return bool(self.task.profile)
        return not (profile.mcp_store_servers and profile.personal_mcp and not profile.mcp_exclude_tools)

    _CLOUD_RESUME_CLEARED_STATE_KEYS = (
        "pending_user_message",
        "pending_user_artifact_ids",
        "pending_user_message_id",
        "pending_user_message_ts",
        "sandbox_id",
        "sandbox_url",
        "sandbox_jwt_kid",
        "sandbox_connect_token",
        "sandbox_backend",
        "failure_error_type",
        ENDED_BY_STALE_SWEEP_STATE_KEY,
        "cancel_requested_at",
        # A resumed run's turns must be able to replace the previous execution's finish report.
        TASK_RUN_FINISH_REPORT_STATE_KEY,
        STOPPED_BEFORE_TURN_CLOSED_STATE_KEY,
    )

    def restore_cloud_resume_state(self, prior_state: dict[str, Any]) -> None:
        # Accounting and callbacks can update unrelated state while a restart is dispatched.
        state = dict(self.state or {})
        for key in ("same_run_resume", "mode", *self._CLOUD_RESUME_CLEARED_STATE_KEYS):
            if key in prior_state:
                state[key] = prior_state[key]
            else:
                state.pop(key, None)
        self.state = state

    @classmethod
    def revoke_agent_egress_registrations(
        cls,
        run_id: str | uuid.UUID,
        *,
        reason: str,
        sandbox_id: str | None = None,
    ) -> int:
        with transaction.atomic():
            run = cls.objects.select_for_update().filter(id=run_id).only("id", "team_id").first()
            if run is None:
                return 0
            registrations = AgentEgressRegistration.objects.for_team(run.team_id).filter(task_run_id=run.id)
            if sandbox_id is not None:
                registrations = registrations.filter(sandbox_id=sandbox_id)
            registrations.filter(revoked=True).update(git_read_grant=None, github_api_read_grant=None)
            return registrations.filter(revoked=False).update(
                revoked=True,
                revoked_at=django_timezone.now(),
                revoked_by="tasks-worker",
                revocation_reason=reason,
                git_read_grant=None,
                github_api_read_grant=None,
            )

    def prepare_for_cloud_resume(self) -> None:
        """
        Restart this cloud run from its existing log and sandbox snapshot.

        The `same_run_resume` flag tells the workflow and sandbox provisioning
        to treat this as a resume of the same run (skip initial prompt, hydrate
        from the existing log) without overloading `resume_from_run_id`, which
        means "continue from a different run".
        """
        self.status = self.Status.QUEUED
        self.environment = self.Environment.CLOUD
        self.queued_at = django_timezone.now()
        self.completed_at = None
        self.error_message = None

        state = self.state or {}
        prior_snapshot_external_id = state.get("snapshot_external_id")
        prior_snapshot_kind = state.get("snapshot_kind")
        prior_snapshot_mount_path = state.get("snapshot_mount_path")
        state["same_run_resume"] = True
        state["mode"] = "interactive"
        # Drop the provider stamp because the resumed run re-resolves its backend from
        # scratch, so a stale `hogland` must not survive to outrank the EU guard, the
        # Modal-only fallbacks, or the flag kill switch on the next context resolution.
        for key in self._CLOUD_RESUME_CLEARED_STATE_KEYS:
            state.pop(key, None)
        self.state = state

        logger.info(
            "prepare_for_cloud_resume",
            run_id=str(self.id),
            task_id=str(self.task_id),
            prior_snapshot_external_id=prior_snapshot_external_id,
            prior_snapshot_kind=prior_snapshot_kind,
            prior_snapshot_mount_path=prior_snapshot_mount_path,
        )

        with transaction.atomic():
            self.revoke_agent_egress_registrations(self.id, reason="cloud_resume")
            self.save(
                update_fields=[
                    "status",
                    "environment",
                    "queued_at",
                    "completed_at",
                    "error_message",
                    "state",
                    "updated_at",
                ]
            )
        self.publish_stream_state_event()

    @classmethod
    def mutate_state_atomic(
        cls,
        run_id: str | uuid.UUID,
        mutator: Callable[[dict[str, Any]], None],
    ) -> dict[str, Any]:
        """Apply a state mutation while holding a row lock on the task run.

        Task-run state is updated from several independent activities. Using a
        locked read avoids stale read-modify-write cycles that can resurrect
        keys another activity has already removed.
        """
        with transaction.atomic():
            locked_task_run = cls.objects.select_for_update().get(id=run_id)
            state = dict(locked_task_run.state or {})
            previous_sandbox = (state.get("sandbox_id"), state.get("sandbox_backend", "modal"))
            mutator(state)
            if previous_sandbox != (state.get("sandbox_id"), state.get("sandbox_backend", "modal")):
                cls.revoke_agent_egress_registrations(run_id, reason="sandbox_changed")
            locked_task_run.state = state
            locked_task_run.save(update_fields=["state", "updated_at"])
            return state

    @classmethod
    def update_state_atomic(
        cls,
        run_id: str | uuid.UUID,
        *,
        updates: dict[str, Any] | None = None,
        remove_keys: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Merge state updates against the latest persisted row state."""

        def _mutator(state: dict[str, Any]) -> None:
            for key in remove_keys or []:
                state.pop(key, None)
            if not updates:
                return
            state.update(updates)
            if "pending_user_message_id" in updates:
                return
            if "pending_user_message" in updates or "pending_user_artifact_ids" in updates:
                stamp_pending_user_message_id(state, refresh=True)

        return cls.mutate_state_atomic(run_id, _mutator)

    @classmethod
    def update_output_atomic(
        cls,
        run_id: str | uuid.UUID,
        *,
        updates: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge output updates against the latest persisted row output.

        Output is written from several independent places (the agent server, the
        PR webhook backstop, the CI follow-up snapshot), so an unlocked
        read-modify-write could resurrect keys another writer already changed.
        Skips the save when nothing changes, so pollers don't churn ``updated_at``.
        """
        with transaction.atomic():
            locked_task_run = cls.objects.select_for_update().get(id=run_id)
            output = dict(locked_task_run.output or {})
            merged = {**output, **updates}
            if merged == output:
                return output
            locked_task_run.output = merged
            locked_task_run.save(update_fields=["output", "updated_at"])
            return merged

    @classmethod
    def clear_sandbox_connection_state_atomic(
        cls,
        run_id: str | uuid.UUID,
        sandbox_id: str,
    ) -> dict[str, Any]:
        def _mutator(state: dict[str, Any]) -> None:
            if state.get("sandbox_id") != sandbox_id:
                return

            for key in ("sandbox_id", "sandbox_url", "sandbox_connect_token", "sandbox_jwt_kid", "sandbox_backend"):
                state.pop(key, None)

        return cls.mutate_state_atomic(run_id, _mutator)

    @staticmethod
    def get_workflow_id(
        task_id: str | uuid.UUID, run_id: str | uuid.UUID, workflow_id_prefix: str | None = None
    ) -> str:
        """Get the Temporal workflow ID for a task run, optionally under a caller-supplied prefix."""
        if workflow_id_prefix:
            return f"{workflow_id_prefix}-{task_id}-{run_id}"
        return f"task-processing-{task_id}-{run_id}"

    @property
    def workflow_id(self) -> str:
        """The run's actual Temporal workflow ID.

        A prefixed dispatch persists the started ID in `state` (it isn't derivable from ids alone);
        the default ID stays derived.
        """
        persisted = self.state.get("workflow_id") if isinstance(self.state, dict) else None
        if persisted:
            return persisted
        return self.get_workflow_id(self.task_id, self.id)

    @staticmethod
    def write_liveness(
        run_id: uuid.UUID | str,
        team_id: int,
        *,
        heartbeat_at: datetime | None = None,
        agent_status: "TaskRun.AgentStatus | None" = None,
    ) -> bool:
        updates: dict[str, Any] = {}
        if heartbeat_at is not None:
            updates["last_heartbeat_at"] = heartbeat_at
        if agent_status is not None:
            updates["agent_status"] = agent_status
        try:
            written = (
                TaskRun.objects.filter(id=run_id, team_id=team_id)
                .exclude(status__in=(TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED))
                .update(**updates)
            )
        except DatabaseError:
            logger.warning("task_run.liveness_write_failed", task_run_id=str(run_id), exc_info=True)
            return False
        return bool(written)

    def set_agent_status(self, agent_status: "TaskRun.AgentStatus") -> None:
        if TaskRun.write_liveness(self.pk, self.team_id, agent_status=agent_status):
            self.agent_status = agent_status

    def record_heartbeat(self) -> None:
        heartbeat_at = django_timezone.now()
        if TaskRun.write_liveness(
            self.pk, self.team_id, heartbeat_at=heartbeat_at, agent_status=TaskRun.AgentStatus.BUSY
        ):
            self.last_heartbeat_at = heartbeat_at
            self.agent_status = TaskRun.AgentStatus.BUSY

    def record_client_heartbeat(self) -> None:
        heartbeat_at = django_timezone.now()
        TaskRun.objects.filter(pk=self.pk, team_id=self.team_id).update(last_heartbeat_at=heartbeat_at)
        self.last_heartbeat_at = heartbeat_at

    def heartbeat_workflow(self, agent_active: bool = False, *, force: bool = False) -> None:
        if not agent_active:
            return

        from products.tasks.backend.redis import get_tasks_cache

        cache_key = f"tasks:task_run:heartbeat:{self.id}:active"
        if not get_tasks_cache().add(cache_key, True, timeout=60) and not force:
            return

        import asyncio

        from posthog.temporal.common.client import sync_connect

        from products.tasks.backend.temporal.process_task.workflow import ProcessTaskWorkflow

        try:
            client = sync_connect()
            handle = client.get_workflow_handle(self.workflow_id)
            asyncio.run(handle.signal(ProcessTaskWorkflow.heartbeat, arg=agent_active))
        except Exception as e:
            logger.warning("task_run.heartbeat_failed", task_run_id=str(self.id), error=str(e))

        self.record_heartbeat()

    def signal_agent_turn_completed(self, *, succeeded: bool = False) -> None:
        import asyncio

        from posthog.temporal.common.client import sync_connect

        from products.tasks.backend.temporal.process_task.workflow import ProcessTaskWorkflow

        try:
            client = sync_connect()
            handle = client.get_workflow_handle(self.workflow_id)

            async def signal_completion() -> None:
                await handle.signal(ProcessTaskWorkflow.agent_state_changed, arg=False)
                await handle.signal(ProcessTaskWorkflow.agent_turn_completed, arg=succeeded)

            asyncio.run(signal_completion())
        except Exception as e:
            logger.warning("task_run.turn_completed_signal_failed", task_run_id=str(self.id), error=str(e))

        self.set_agent_status(TaskRun.AgentStatus.READY)

    def signal_agent_boot_milestone(
        self, milestone: Literal["agent_command_dispatched", "agent_activity_observed"]
    ) -> bool:
        import asyncio

        from posthog.temporal.common.client import sync_connect

        self.set_agent_status(TaskRun.AgentStatus.BUSY)

        try:
            client = sync_connect()
            handle = client.get_workflow_handle(self.workflow_id)
            asyncio.run(handle.signal(milestone))
            return True
        except Exception as e:
            logger.warning(
                "task_run.agent_boot_milestone_failed",
                task_run_id=str(self.id),
                milestone=milestone,
                error=str(e),
            )
            return False

    def signal_client_activity(self) -> None:
        from products.tasks.backend.redis import get_tasks_cache

        cache_key = f"tasks:task_run:client_activity:{self.id}"
        if not get_tasks_cache().add(cache_key, True, timeout=60):
            return

        import asyncio

        from posthog.temporal.common.client import sync_connect

        from products.tasks.backend.temporal.process_task.workflow import ProcessTaskWorkflow

        try:
            client = sync_connect()
            handle = client.get_workflow_handle(self.workflow_id)
            asyncio.run(handle.signal(ProcessTaskWorkflow.client_activity))
        except Exception as e:
            logger.warning("task_run.client_activity_signal_failed", task_run_id=str(self.id), error=str(e))
            return
        self.record_client_heartbeat()

    @property
    def log_url(self) -> str:
        """Generate the S3 path for this run's logs."""
        return f"{self.get_task_s3_prefix()}/run_{self.id}.jsonl"

    @property
    def log(self) -> TaskRunLog:
        return TaskRunLog(key=self.log_url)

    def get_task_s3_prefix(self) -> str:
        """Base prefix for task-scoped objects in S3."""
        return f"{team_task_logs_s3_prefix(self.team_id)}task_{self.task_id}"

    def get_artifact_s3_prefix(self) -> str:
        """Base prefix for storing artifacts in S3."""
        return f"{team_task_artifacts_s3_prefix(self.team_id)}task_{self.task_id}/run_{self.id}"

    def supports_github_api_resume(self, *, reserve_successor: bool = False) -> bool:
        return supports_github_api_resume(
            run_id=self.id,
            task_id=self.task_id,
            team_id=self.team_id,
            database=router.db_for_write(TaskRun),
            reserve_successor=reserve_successor,
        )

    def get_resume_chain(self, max_depth: int = 10) -> list["TaskRun"]:
        """Walk `state.resume_from_run_id` from this run upward.

        Returns runs ordered oldest-ancestor → ... → parent → this. Bounded
        depth and a seen-set guard against cycles. The walk is scoped to this
        task — a stale cross-task `resume_from_run_id` is silently dropped.

        Loads one row per ancestor, so the cost follows the chain depth and not
        the number of runs on the task.
        """
        chain: list[TaskRun] = [self]
        seen: set[str] = {str(self.id)}
        current = self
        while len(chain) <= max_depth:
            prior_id_raw = (current.state or {}).get("resume_from_run_id")
            if not prior_id_raw:
                break
            try:
                prior_id = str(uuid.UUID(str(prior_id_raw)))
            except (ValueError, TypeError):
                break
            if prior_id in seen:
                break
            seen.add(prior_id)
            # Walking the chain only needs id/state/artifacts, the bits that
            # `log_url` derives from (team_id, task_id), and created_at for the
            # Pi run markers. Fetching the full row would pull every column.
            prior = (
                self.task.runs.only("id", "team_id", "task_id", "state", "artifacts", "created_at")
                .filter(id=prior_id)
                .first()
            )
            if prior is None:
                break
            chain.append(prior)
            current = prior
        chain.reverse()
        return chain

    def get_history_chain(self, max_depth: int = 10) -> list["TaskRun"]:
        """The runs whose logs make up this run's conversation, oldest first, ending with this run.

        An ACP run continues its parent through `state.resume_from_run_id`, so its history is the
        resume chain. A resumed Pi run continues a task session instead: the Pi server reopens the
        session rather than replaying a parent run, so its history is the earlier runs of that
        session. Only the `logs` endpoint reads this; resume and artifact lookups keep the resume chain.
        """
        if (
            not (self.state or {}).get("resume_from_run_id")
            and self.active_task_session_id is not None
            and self.task.runtime == Task.Runtime.PI
        ):
            return self._task_session_chain(max_depth)
        return self.get_resume_chain(max_depth)

    def _task_session_chain(self, max_depth: int) -> list["TaskRun"]:
        earlier = list(
            self.task.runs.only("id", "team_id", "task_id", "state", "created_at")
            .filter(active_task_session_id=self.active_task_session_id, created_at__lt=self.created_at)
            .order_by("-created_at")[:max_depth]
        )
        earlier.reverse()
        return [*earlier, self]

    def find_artifact_in_resume_chain(self, storage_path: str) -> dict | None:
        """Find an artifact by storage_path on this run or any ancestor in the resume chain."""
        # Iterate newest-first since artifact is more likely to be on this run.
        for run in reversed(self.get_resume_chain()):
            for entry in run.artifacts or []:
                if entry.get("storage_path") == storage_path:
                    return entry
        return None

    @staticmethod
    def _is_agent_message_chunk(entry: dict) -> bool:
        """Check if an entry is an agent_message_chunk event."""
        notification = entry.get("notification", {})
        if not isinstance(notification, dict):
            return False
        if notification.get("method") != "session/update":
            return False
        params = notification.get("params", {})
        update = params.get("update", {}) if isinstance(params, dict) else {}
        return update.get("sessionUpdate") == "agent_message_chunk" if isinstance(update, dict) else False

    def append_log(
        self,
        entries: list[dict],
        *,
        lock_attempts: int = 3,
        batch_id: str | None = None,
        sent_by_run_sandbox: bool = False,
    ):
        """Append log entries to S3 storage.

        `lock_attempts` is how often to wait for the per-log append lock before raising
        TaskRunLogAppendUnserialized; a caller that retries the append itself passes 1.
        """
        entries = [e for e in entries if not self._is_agent_message_chunk(e)]
        if not entries:
            return
        if not TaskRun.objects.filter(pk=self.pk).exists():
            logger.info("task_run.append_log_skipped_run_deleted", task_run_id=str(self.pk), team_id=self.team_id)
            return

        append_jsonl_object(self.log_url, entries, lock_attempts=lock_attempts, batch_id=batch_id)

        self._mirror_logs_to_posthog_logs(entries)
        self._capture_memory_reads(entries, sent_by_run_sandbox)

    @property
    def has_pending_followup_messages(self) -> bool:
        """The persisted view of the workflow's in-memory follow-up queue.

        A caller outside the workflow reads this to tell that a user queued more work which
        the agent has not picked up yet.
        """
        return bool(_read_pending_followup_messages(self.state))

    def record_pending_followup_message(self, message_id: str, content: str, *, accepted_at: datetime) -> None:
        record = {
            "id": message_id[:MAX_PENDING_FOLLOWUP_MESSAGE_ID_CHARS],
            "content": content[:MAX_PENDING_FOLLOWUP_CONTENT_CHARS],
            "ts": accepted_at.isoformat(),
        }

        def _mutator(state: dict[str, Any]) -> None:
            entries = [entry for entry in _read_pending_followup_messages(state) if entry.get("id") != record["id"]]
            entries.append(record)
            state[PENDING_FOLLOWUP_MESSAGES_STATE_KEY] = entries[-MAX_PENDING_FOLLOWUP_MESSAGES:]

        self.state = TaskRun.mutate_state_atomic(self.id, _mutator)

    def clear_echoed_followup_messages(self, entries: list[dict]) -> None:
        if not _read_pending_followup_messages(self.state):
            return
        echoed = _session_prompt_texts(entries)
        if not echoed:
            return

        def _mutator(state: dict[str, Any]) -> None:
            unclaimed = list(echoed)
            remaining = []
            for entry in _read_pending_followup_messages(state):
                content = entry["content"].strip()
                claimed = next(
                    (index for index, text in enumerate(unclaimed) if _followup_matches_prompt(content, text)),
                    None,
                )
                if claimed is None:
                    remaining.append(entry)
                else:
                    unclaimed.pop(claimed)
            if remaining:
                state[PENDING_FOLLOWUP_MESSAGES_STATE_KEY] = remaining
            else:
                state.pop(PENDING_FOLLOWUP_MESSAGES_STATE_KEY, None)

        self.state = TaskRun.mutate_state_atomic(self.id, _mutator)

    def _capture_memory_reads(self, entries: list[dict], sent_by_run_sandbox: bool) -> None:
        if not sent_by_run_sandbox:
            return
        try:
            latest_timestamp = django_timezone.now() + MAX_MEMORY_READ_CLOCK_SKEW
            reads: dict[tuple[str, str, str], tuple[dict[str, Any], datetime | None]] = {}
            for entry in entries:
                notification = entry.get("notification")
                if not isinstance(notification, dict) or notification.get("method") != MEMORY_READ_METHOD:
                    continue
                params = notification.get("params")
                if not isinstance(params, dict):
                    continue
                slug, file, tool, tool_call_id = (params.get(key) for key in ("slug", "file", "tool", "toolCallId"))
                if not (
                    isinstance(slug, str)
                    and isinstance(file, str)
                    and isinstance(tool, str)
                    and isinstance(tool_call_id, str)
                ):
                    continue
                agent_id = params.get("agentId")
                properties = {
                    "slug": slug[:MAX_MEMORY_READ_FIELD_CHARS],
                    "file": file[:MAX_MEMORY_READ_FIELD_CHARS],
                    "tool": tool[:MAX_MEMORY_READ_FIELD_CHARS],
                    "agent_id": agent_id[:MAX_MEMORY_READ_FIELD_CHARS] if isinstance(agent_id, str) else None,
                }
                timestamp = _parse_entry_timestamp(entry.get("timestamp"))
                if timestamp is not None and not self.created_at <= timestamp <= latest_timestamp:
                    timestamp = None
                reads.setdefault((tool_call_id, slug, file), (properties, timestamp))
                if len(reads) >= MAX_MEMORY_READS_PER_APPEND:
                    break
            for (tool_call_id, slug, file), (properties, timestamp) in reads.items():
                self.capture_event(
                    "agent_memory_read",
                    properties,
                    event_uuid=str(uuid.uuid5(self.id, f"{tool_call_id}:{slug}:{file}")),
                    timestamp=timestamp,
                )
        except Exception as e:
            logger.warning("task_run.capture_memory_reads_failed", task_run_id=str(self.id), error=str(e))

    def _mirror_logs_to_posthog_logs(self, entries: list[dict]) -> None:
        """Mirror persisted entries into the PostHog Logs product via stdout (dogfooding).

        Fire-and-forget: mirroring failures must never break the run's log write.
        """
        from products.tasks.backend.feature_flags import agent_otel_telemetry_enabled_for_state
        from products.tasks.backend.logic.services.run_log_mirror import mirror_entries, mirroring_enabled

        if not settings.TASK_RUN_LOGS_MIRROR_ORIGIN_PRODUCTS:
            return

        # Fail closed while the dispatch stamp is absent, so runs that never dispatch stay unmirrored.
        if not agent_otel_telemetry_enabled_for_state(self.state if isinstance(self.state, dict) else None):
            return

        try:
            origin_product = self.task.origin_product
            if not mirroring_enabled(origin_product):
                return

            mirror_entries(
                entries,
                team_id=self.team_id,
                task_id=str(self.task_id),
                run_id=str(self.id),
                origin_product=origin_product,
            )
        except Exception as e:
            logger.warning(
                "task_run.mirror_logs_to_posthog_logs_failed",
                task_run_id=str(self.id),
                error=str(e),
            )

    def _effective_toggle(self, name: str) -> bool | None:
        """Toggle posture for analytics: the launch-persisted effective value, falling
        back to the user's explicit override for runs that never launched."""
        state = self.state if isinstance(self.state, dict) else {}
        value = state.get(f"{name}_effective", state.get(f"{name}_enabled"))
        return value if isinstance(value, bool) else None

    def effective_rtk(self) -> bool | None:
        return self._effective_toggle("rtk")

    def effective_benjamin(self) -> bool | None:
        return self._effective_toggle("benjamin")

    def _analytics_usage_properties(self) -> dict:
        """Token usage and rtk posture for analytics events.

        The agent-server merges cumulative usage into ``state.token_usage`` as turns
        settle.
        """
        props: dict = {}
        state = self.state if isinstance(self.state, dict) else {}
        usage = state.get("token_usage")
        if isinstance(usage, dict):
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "thought_tokens",
                "total_tokens",
                "turns",
            ):
                value = usage.get(key)
                if isinstance(value, int | float) and not isinstance(value, bool):
                    props["usage_turns" if key == "turns" else key] = value
        rtk = self.effective_rtk()
        if rtk is not None:
            props["rtk_enabled"] = rtk
        benjamin = self.effective_benjamin()
        if benjamin is not None:
            props["benjamin_enabled"] = benjamin
        benjamin_version = state.get("benjamin_version")
        if isinstance(benjamin_version, str) and benjamin_version:
            props["benjamin_version"] = benjamin_version
        agent_version = state.get("agent_version")
        if isinstance(agent_version, str) and agent_version:
            props["agent_version"] = agent_version
        agent_version_expected = state.get("agent_version_expected")
        if isinstance(agent_version_expected, str) and agent_version_expected:
            props["agent_version_expected"] = agent_version_expected
            if isinstance(agent_version, str) and agent_version:
                props["agent_version_matches_pin"] = agent_version == agent_version_expected
        budget = state.get("budget_guard")
        if isinstance(budget, dict):
            for key in ("cap_usd", "spent_usd", "estimated_usd", "sdk_total_usd"):
                value = budget.get(key)
                if isinstance(value, int | float) and not isinstance(value, bool):
                    props[f"budget_{key}"] = value
            for key in ("stage", "mode"):
                value = budget.get(key)
                if isinstance(value, str) and value:
                    props[f"budget_{key}"] = value
            steers = budget.get("steers")
            if isinstance(steers, list):
                props["budget_steers"] = len(steers)
                props["budget_steers_delivered"] = sum(
                    1 for steer in steers if isinstance(steer, dict) and steer.get("delivered") is True
                )
        return props

    @property
    def startup_requested_at(self) -> str | None:
        if is_same_run_resume_state(self.state):
            return self.queued_at.isoformat() if self.queued_at else None
        value = (self.state or {}).get("startup_requested_at")
        return value if isinstance(value, str) else None

    def analytics_properties(self) -> dict:
        """Run context shared by run events and GitHub PR attribution."""
        return {
            "task_id": str(self.task_id),
            "run_id": str(self.id),
            "team_id": self.team_id,
            "repository": self.task.repository,
            "repositories": (self.state or {}).get("repositories")
            or self.task.repositories
            or ([self.task.repository] if self.task.repository else []),
            # Repositories the run's token covers beyond what it clones, to measure that grant's adoption.
            "github_extra_access_repository_count": len(
                set((self.state or {}).get("github_access_repositories") or [])
                - set((self.state or {}).get("repositories") or [])
            ),
            "origin_product": self.task.origin_product,
            "title": self.task.title,
            "signal_report_id": str(self.task.signal_report_source_id) if self.task.signal_report_source_id else None,
            "environment": self.environment,
            # The bare `environment` property gets clobbered by the analytics
            # client's deployment-region super-property, so ship the run's
            # local/cloud value under an unclobbered name too.
            "run_environment": self.environment,
            "startup_requested_at": self.startup_requested_at,
            "mode": self.mode,
            "started_by_agent_sandbox": "agent_parent_task_id" in (self.state or {}),
            "slack_session_id": self._slack_session_id(),
            **self._analytics_usage_properties(),
        }

    def _slack_session_id(self) -> str | None:
        """The Slack thread this run answers, in the shape the Slack app's mention and reply events use."""
        if self.task.origin_product != Task.OriginProduct.SLACK:
            return None
        from products.slack_app.backend.analytics import slack_session_id  # noqa: PLC0415

        try:
            thread = self.task.slack_thread_mappings.values_list("slack_workspace_id", "channel", "thread_ts").first()
            return slack_session_id(*thread) if thread else None
        except Exception:
            # task_run_created reads this in a commit callback, where a raise would fail the caller after the run exists.
            logger.warning("task_run.slack_session_id_lookup_failed", run_id=str(self.id), exc_info=True)
            return None

    def capture_event(
        self,
        event: str,
        properties: dict | None = None,
        event_uuid: str | None = None,
        distinct_id_override: str | None = None,
        timestamp: datetime | None = None,
    ) -> bool:
        """Capture an analytics event for this run. Returns False when it never reached capture.

        The exception stays swallowed — no caller wants a failed analytics call to fail their
        work — but the outcome is reported so callers tracking event loss can count it.
        """
        try:
            # The override lets the PR webhook attribute pr_merged to the GitHub user who
            # actually merged, rather than the task's assigned user.
            distinct_id = distinct_id_override or (
                str(self.task.created_by.distinct_id)
                if self.task.created_by_id and self.task.created_by
                else str(self.team.uuid)
            )
            all_properties = self.analytics_properties()
            if properties:
                all_properties.update(properties)
            if self.task.profile == "context_layer.dream" and event in {
                "task_run_created",
                "task_run_completed",
                "task_run_failed",
                "task_run_structured_result",
            }:
                all_properties["$update_person_last_seen_at"] = False
            capture_kwargs: dict = {
                "distinct_id": distinct_id,
                "event": event,
                "properties": all_properties,
                "groups": groups(team=self.team),
                "send_feature_flags": event not in {"task_run_created", "agent_memory_read"},
            }
            if event_uuid:
                capture_kwargs["uuid"] = event_uuid
            if timestamp:
                capture_kwargs["timestamp"] = timestamp
            posthoganalytics.capture(**capture_kwargs)
        except Exception as e:
            logger.warning("task_run.capture_event_failed", analytics_event=event, error=str(e))
            return False
        return True

    def failure_sandbox_backend_properties(self) -> dict[str, str]:
        state = self.state if isinstance(self.state, dict) else {}
        if not state.get("sandbox_id"):
            return {}
        backend = state.get("sandbox_backend")
        if backend in ("modal", "hogland"):
            return {"sandbox_backend": backend}
        if backend is None:
            return {"sandbox_backend": "modal"}
        return {}

    def _duration_seconds(self) -> float:
        if self.completed_at and self.created_at:
            return round((self.completed_at - self.created_at).total_seconds(), 1)
        return 0.0

    def _save_terminal_status(
        self, update_fields: list[str], *, expected_status: str | None = None
    ) -> Literal["moved", "repeated", "refused"]:
        """Reads the status under the row lock that the run PATCH and the status activity also take,
        so a concurrent terminal write cannot make two writers each report the transition.
        """
        with transaction.atomic():
            # Match start_task_run's lock order: saving the run also bumps its task's activity.
            Task.objects.select_for_update().get(pk=self.task_id)
            stored_status = (
                TaskRun.objects.select_for_update().filter(pk=self.pk).values_list("status", flat=True).first()
            )
            if stored_status is None:
                return "refused"
            if expected_status is None:
                refused = stored_status != self.status and stored_status in {
                    self.Status.COMPLETED,
                    self.Status.FAILED,
                    self.Status.CANCELLED,
                }
            else:
                refused = stored_status != expected_status
            if refused:
                logger.info(
                    "task_run.terminal_overwrite_skipped",
                    task_run_id=str(self.id),
                    stored_status=stored_status,
                    expected_status=expected_status,
                    new_status=self.status,
                )
                self.refresh_from_db(fields=update_fields)
                return "refused"
            self.save(update_fields=update_fields)
        return "repeated" if stored_status == self.status else "moved"

    def mark_completed(self, *, notify: bool = True, analytics_properties: dict | None = None) -> bool:
        """Mark the progress as completed.

        ``notify=False`` skips the push notification — for janitor-style finalization of a run
        the user is no longer watching, where a "finished" ping long after the fact is noise.
        ``analytics_properties`` are merged into the ``task_run_completed`` capture so swept
        completions stay distinguishable from organic ones.
        """
        self.status = self.Status.COMPLETED
        self.completed_at = django_timezone.now()
        write = self._save_terminal_status(["status", "completed_at"])
        if write == "refused":
            return False
        if write == "moved":
            observe_task_run_terminal(self, error_type=None, termination_reason=None)
        self.publish_stream_state_event()
        self.capture_event(
            "task_run_completed",
            {"duration_seconds": self._duration_seconds(), **(analytics_properties or {})},
        )
        if notify:
            from products.tasks.backend.push_dispatcher import notify_task_run_completed

            notify_task_run_completed(self)
        return True

    def track_structured_result(self):
        """Track a structured result event with properties from the run output."""
        if not self.output:
            return

        try:
            self.capture_event("task_run_structured_result", {"result": self.output})
        except Exception as e:
            logger.warning(
                "task_run.track_structured_result_failed",
                task_run_id=str(self.id),
                error=str(e),
            )

    def mark_failed(self, error: str, error_type: str | None = None, *, expected_status: str | None = None) -> bool:
        """Mark the progress as failed with an error message."""
        self.status = self.Status.FAILED
        self.error_message = error
        self.completed_at = django_timezone.now()
        write = self._save_terminal_status(["status", "error_message", "completed_at"], expected_status=expected_status)
        if write == "refused":
            return False
        if write == "moved":
            observe_task_run_terminal(self, error_type=error_type, termination_reason=None)
        self.publish_stream_state_event()
        self.capture_event(
            "task_run_failed",
            {
                "error_message": truncate_error_message(error),
                "error_type": error_type or "unspecified",
                "duration_seconds": self._duration_seconds(),
                **self.failure_sandbox_backend_properties(),
            },
        )
        from products.tasks.backend.push_dispatcher import notify_task_run_failed

        notify_task_run_failed(self)
        return True

    def build_stream_state_event(self) -> dict[str, Any]:
        # Workflow tasks are team-readable, but their summaries can contain private trigger context.
        can_stream_summary = self.task.origin_product != Task.OriginProduct.WORKFLOW
        stream_task_summary = self.task_summary if can_stream_summary else None
        return {
            "type": "task_run_state",
            "run_id": str(self.id),
            "task_id": str(self.task_id),
            "status": self.status,
            "stage": self.stage,
            "output": self.output,
            "task_summary": stream_task_summary,
            "task_tags": self.task_tags if can_stream_summary else [],
            "branch": self.branch,
            "error_message": self.error_message,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }

    def publish_stream_event(self, event: dict[str, Any]) -> str | None:
        """The stream id of the live write, or ``None`` when it was skipped or failed."""
        return publish_task_run_stream_event(
            str(self.id),
            event,
            run_uses_dedicated_stream(self.state),
            presence_gated=run_stream_presence_gated(self.state),
            origin_product=self.task.origin_product,
        )

    def publish_stream_state_event(self) -> None:
        self.publish_stream_event(self.build_stream_state_event())

    def build_notification_event(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A server-originated notification in the ACP envelope agent-server frames use."""
        return {
            "type": "notification",
            "timestamp": django_timezone.now().isoformat(),
            "notification": {"jsonrpc": "2.0", "method": method, "params": params},
        }

    def emit_console_event(self, level: LogLevel, message: str) -> None:
        """Emit a console-style log event in ACP notification format."""
        event = {
            "type": "notification",
            "timestamp": django_timezone.now().isoformat(),
            "notification": {
                "jsonrpc": "2.0",
                "method": "_posthog/console",
                "params": {
                    "sessionId": str(self.id),
                    "level": level,
                    "message": message,
                },
            },
        }
        self.append_log([event])
        self.publish_stream_event(event)

    def emit_conversation_cleared(self) -> None:
        """Record a `/clear` that had no sandbox to run it.

        A live run clears through the agent, which swaps in a fresh agent session and
        emits this marker itself. A finished run has no sandbox, and booting one just to
        clear it would cost a whole run, so the marker is written straight to the log.
        Resume reads a chain's logs concatenated and rebuilds only the turns after the
        marker, so the next run continues the task with an empty conversation while its
        artifacts and visible history stay intact.

        The `/clear` message is recorded ahead of the marker, matching the agent, so the
        transcript shows what the user typed and rehydration drops it with everything
        else on the pre-clear side. It carries the `importedUserPrompt` tag because the
        desktop client renders user turns from `session/prompt` requests and drops raw
        `user_message_chunk`s; the tag tells its log replay to promote the chunk into one.

        The marker carries no `sessionId`: there is no agent session behind it, and
        resume reads that field to decide which session to continue.

        A repeat call while the log already ends at the boundary appends nothing, so a
        double-submitted or retried clear doesn't stack duplicate markers.
        """
        if self._log_tail_is_conversation_cleared():
            return
        timestamp = django_timezone.now().isoformat()
        events = [
            {
                "type": "notification",
                "timestamp": timestamp,
                "notification": {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": str(self.id),
                        "update": {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"type": "text", "text": "/clear"},
                            "_meta": {"importedUserPrompt": True},
                        },
                    },
                },
            },
            {
                "type": "notification",
                "timestamp": timestamp,
                "notification": {
                    "jsonrpc": "2.0",
                    "method": "_posthog/conversation_cleared",
                    "params": {},
                },
            },
        ]
        self.append_log(events)
        for event in events:
            self.publish_stream_event(event)

    def _log_tail_is_conversation_cleared(self) -> bool:
        # Reads the whole object because S3 offers no cheap tail read; clears are rare
        # and the subsequent append re-reads it anyway.
        content = read_run_log(self.log)
        last_line = content.strip().rsplit("\n", 1)[-1]
        if not last_line:
            return False
        try:
            entry = json.loads(last_line)
        except json.JSONDecodeError:
            return False
        if not isinstance(entry, dict):
            return False
        notification = entry.get("notification")
        return isinstance(notification, dict) and notification.get("method") == "_posthog/conversation_cleared"

    def emit_progress_event(
        self,
        step: str,
        status: str,
        label: str,
        group: str,
        detail: Optional[str] = None,
    ) -> None:
        """Emit a structured progress notification in ACP format.

        Consumed by the desktop client as `_posthog/progress`. Events sharing a
        `group` coalesce into a single collapsible card on the client, so the
        backend decides grouping granularity by picking a phase id (e.g.
        `"setup"`, `"pr_create"`).
        """
        event = self.build_progress_event(step, status, label, group, detail)
        self.append_log([event])
        self.publish_stream_event(event)

    def ci_progress_step_announced(self) -> bool:
        """Whether this run has a "Keeping CI green" step waiting to be closed."""
        state = self.state if isinstance(self.state, dict) else {}
        return bool(state.get(PR_LOOP_ENABLED_STATE_KEY)) and bool(read_pr_urls(self.output))

    def close_ci_progress_step(self) -> None:
        """Complete the "Keeping CI green" step so a finished run shows no spinning CI row."""
        if not self.ci_progress_step_announced():
            return
        try:
            self.emit_progress_event("ci", "completed", "Keeping CI green", "setup")
        except Exception:
            logger.warning("task_run.ci_progress_close_failed", run_id=str(self.id), exc_info=True)

    def build_progress_event(
        self,
        step: str,
        status: str,
        label: str,
        group: str,
        detail: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "sessionId": str(self.id),
            "step": step,
            "status": status,
            "label": label,
            "group": group,
        }
        if detail is not None:
            params["detail"] = detail
        return {
            "type": "notification",
            "timestamp": django_timezone.now().isoformat(),
            "notification": {
                "jsonrpc": "2.0",
                "method": "_posthog/progress",
                "params": params,
            },
        }

    def emit_sandbox_output(self, stdout: str, stderr: str, exit_code: int) -> None:
        """Emit sandbox execution output as ACP notification."""
        event = {
            "type": "notification",
            "timestamp": django_timezone.now().isoformat(),
            "notification": {
                "jsonrpc": "2.0",
                "method": "_posthog/sandbox_output",
                "params": {
                    "sessionId": str(self.id),
                    "stdout": stdout,
                    "stderr": stderr,
                    "exitCode": exit_code,
                },
            },
        }
        self.append_log([event])
        self.publish_stream_event(event)

    @property
    def ownership_version(self) -> str | None:
        return OwnershipVersion.of(self)

    def matches_task_ownership(self, task: Task | None = None) -> bool:
        current_task = task or self.task
        return self.ownership_version == current_task.ownership_version

    @property
    def is_terminal(self) -> bool:
        return self.status in {self.Status.COMPLETED, self.Status.FAILED, self.Status.CANCELLED}

    @property
    def finish_report(self) -> str | None:
        if not (self.state or {}).get(TASK_RUN_FINISH_REPORT_STATE_KEY):
            return None
        report = self.output.get("final_message") if isinstance(self.output, dict) else None
        return report if isinstance(report, str) and report else None

    def delete(self, *args, **kwargs):
        raise Exception("Cannot delete TaskRun. Task runs are immutable records.")


class AgentEgressRegistration(models.Model):
    execution_id = models.UUIDField(unique=True, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task_run = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name="egress_registrations")
    sandbox_id = models.CharField(max_length=255, null=True)
    region = models.CharField(max_length=32)
    actor_id = models.PositiveBigIntegerField()
    actor_epoch = models.PositiveBigIntegerField()
    task_ownership_version = models.TextField(null=True)
    authority = models.CharField(max_length=259)
    relay_key_sha256 = models.CharField(max_length=43)
    lease_expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    created_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.CharField(max_length=64, null=True)
    revocation_reason = models.CharField(max_length=64, null=True)
    git_read_grant = EncryptedJSONStringField(null=True)
    git_read_grant_version = models.UUIDField(null=True, editable=False)
    github_api_read_grant = EncryptedJSONStringField(null=True)
    github_api_read_grant_version = models.UUIDField(null=True, editable=False)

    objects = EnvironmentScopedManager()

    class Meta:
        db_table = "posthog_agent_egress_registration"
        constraints = [
            models.UniqueConstraint(
                fields=["task_run"], condition=models.Q(revoked=False), name="agent_egress_active_run_unique"
            ),
        ]


class TaskStatusChange(TeamScopedRootMixin, UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="status_changes", db_constraint=False, db_index=False
    )
    run_id = models.UUIDField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Task.Status)
    reason = models.CharField(max_length=32, choices=Task.StatusReason, null=True, blank=True)
    detail = models.TextField(null=True, blank=True)
    changed_by = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_status_change"
        indexes = [
            models.Index(fields=["task", "-created_at"], name="task_status_change_task_idx"),
        ]


class TaskRunGatewayRequest(TeamScopedRootMixin, UUIDModel):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task_run_id = models.UUIDField()
    request_id = models.CharField(max_length=255)
    created_at = models.DateTimeField(default=django_timezone.now)

    class Meta:
        db_table = "posthog_task_run_gateway_request"
        constraints = [
            models.UniqueConstraint(
                fields=["task_run_id", "request_id"],
                name="task_run_gateway_request_unique",
            )
        ]
        indexes = [
            models.Index(fields=["task_run_id", "created_at"], name="task_run_gw_request_idx"),
        ]


class TaskWorkflowDispatch(TeamScopedRootMixin):
    class Kind(models.TextChoices):
        CREATE = "create", "create"
        RESTART = "restart", "restart"

    class Status(models.TextChoices):
        PENDING = "pending", "pending"
        CLAIMED = "claimed", "claimed"
        ACCEPTED = "accepted", "accepted"
        DEAD = "dead", "dead"

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    task_run = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name="workflow_dispatches", db_index=False)
    workflow_id = models.CharField(max_length=512)
    dispatch_kind = models.CharField(max_length=16, choices=Kind.choices)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempt_count = models.PositiveIntegerField(default=0)
    enqueued_at = models.DateTimeField(default=django_timezone.now)
    next_attempt_at = models.DateTimeField(default=django_timezone.now)
    claimed_by = models.CharField(max_length=128, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_taskworkflowdispatch"
        constraints = [
            models.UniqueConstraint(fields=["task_run", "dispatch_kind"], name="uniq_dispatch_per_run_kind"),
            models.CheckConstraint(
                name="accepted_at_iff_accepted",
                condition=models.Q(status="accepted", accepted_at__isnull=False)
                | (~models.Q(status="accepted") & models.Q(accepted_at__isnull=True)),
            ),
        ]
        indexes = [
            models.Index(
                fields=["next_attempt_at", "created_at"],
                condition=models.Q(status="pending"),
                name="twd_pending_due_order",
            ),
            models.Index(
                fields=["lease_expires_at", "next_attempt_at", "created_at"],
                condition=models.Q(status="claimed"),
                name="twd_claimed_lease_order",
            ),
            models.Index(fields=["team", "created_at"], name="twd_team_created"),
        ]


class TaskArtifact(TeamScopedRootMixin, UUIDModel):
    class ArtifactType(models.TextChoices):
        SLACK_MESSAGE = "slack_message", "Slack message"
        SLACK_CANVAS = "slack_canvas", "Slack canvas"
        DOCUMENT = "document", "Document"
        SPREADSHEET = "spreadsheet", "Spreadsheet"
        DASHBOARD = "dashboard", "Dashboard"
        FILE = "file", "File"
        GITHUB_PR = "github_pr", "GitHub PR"

    class Adapter(models.TextChoices):
        SLACK_MESSAGE = "slack_message", "Slack message"
        SLACK_CANVAS = "slack_canvas", "Slack canvas"
        SLACK_FILE = "slack_file", "Slack file"
        DOCUMENT_CONNECTOR = "document_connector", "Document connector"
        GITHUB_PR = "github_pr", "GitHub PR"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FAILED = "failed", "Failed"

    # App-level scoping is enforced by TeamScopedRootMixin; avoid locking the hot Team/User tables.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="living_artifacts")
    task_run = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name="living_artifacts")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    name = models.CharField(max_length=255)
    artifact_type = models.CharField(max_length=32, choices=ArtifactType)
    adapter = models.CharField(max_length=32, choices=Adapter)
    status = models.CharField(max_length=16, choices=Status, default=Status.ACTIVE, db_default=Status.ACTIVE)
    location = models.JSONField(
        default=dict, db_default=models.Value("{}"), help_text="Adapter-specific location data."
    )
    metadata = models.JSONField(
        default=dict, db_default=models.Value("{}"), help_text="Adapter-specific artifact metadata."
    )
    versions = models.JSONField(
        default=list, db_default=models.Value("[]"), help_text="Chronological artifact versions."
    )
    current_version = models.PositiveIntegerField(default=1, db_default=1)
    # Slack delivery exchanges this for an anonymous image url that bypasses export access
    # checks, so it's a dedicated column the API never accepts from callers — only the chart
    # endpoint sets it, for an export it rendered itself. Plain id, not an FK: exports live in
    # another product and expire on their own TTL; delivery treats a dangling id as no link.
    export_asset_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_artifact"
        indexes = [
            models.Index(fields=["team", "task", "-updated_at"], name="task_artifact_team_task_idx"),
            models.Index(fields=["team", "task_run", "-updated_at"], name="task_artifact_team_run_idx"),
        ]

    def __str__(self):
        return f"{self.name} ({self.artifact_type})"


class TaskSearchDocument(TeamScopedRootMixin, UUIDModel):
    """Small, rebuildable search projection for Desktop's global command menu."""

    class Kind(models.TextChoices):
        TASK = "task", "Task"
        PULL_REQUEST = "pull_request", "Pull request"
        ARTIFACT = "artifact", "Artifact"
        CHANNEL = "channel", "Channel"
        CANVAS = "canvas", "Canvas"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    task_run = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    channel = models.ForeignKey(Channel, on_delete=models.SET_NULL, related_name="+", null=True, blank=True)
    kind = models.CharField(max_length=32, choices=Kind)
    source_key = models.CharField(max_length=512)
    title = models.CharField(max_length=512)
    subtitle = models.CharField(max_length=512, blank=True, default="")
    search_text = models.TextField()
    exact_identifiers = ArrayField(models.CharField(max_length=512), default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=django_timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_task_search_document"
        constraints = [
            models.UniqueConstraint(fields=["team", "kind", "source_key"], name="task_search_doc_source_unique")
        ]
        indexes = [
            models.Index(fields=["team", "kind"], name="task_search_doc_team_kind_idx"),
            GinIndex(fields=["exact_identifiers"], name="task_search_doc_exact_gin"),
            GinIndex(fields=["search_text"], name="task_search_doc_text_trgm", opclasses=["gin_trgm_ops"]),
        ]


class SandboxSession(TeamScopedRootMixin, UUIDModel):
    """Usage ledger for one cloud sandbox: when it ran, its resource shape, and which
    slice of its lifetime is attributable to a user.

    One row per sandbox, keyed on the provider sandbox id and upserted by the
    provisioning activity so activity retries stay idempotent. Rows record raw usage
    only — pricing/credit conversion happens downstream at aggregation time
    (see logic/services/sandbox_usage.py). Pre-warmed sandboxes stay unattributed
    (``user_attributed_at`` NULL, on PostHog's dime) until a user claims the run with
    their first message; the boundary timestamps are deliberately redundant so any
    future billable-window policy (wall-clock, active-plus-grace, ...) can be computed
    from the ledger without a backfill.
    """

    class EndedReason(models.TextChoices):
        CLEANUP = "cleanup", "Cleanup"
        REAPED = "reaped", "Reaped"
        TTL_SWEEP = "ttl_sweep", "TTL sweep"

    class ComputeSettleParkReason(models.TextChoices):
        HTTP_400 = "http_400", "HTTP 400"
        HTTP_402 = "http_402", "HTTP 402"
        HTTP_409 = "http_409", "HTTP 409"
        ATTEMPTS_EXHAUSTED = "attempts_exhausted", "Attempts exhausted"
        UNEXPECTED_STATUS = "unexpected_status", "Unexpected status"

    # db_constraint=False on the team FK: adding an FK constraint to that hot table
    # locks it and stalls deploys; Django still enforces the relation and on_delete at
    # the app level (see safe-django-migrations.md).
    # db_index=False: sandbox_session_team_attr_idx leads with team_id and serves every team filter.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False, db_index=False
    )
    task_run = models.ForeignKey("tasks.TaskRun", on_delete=models.CASCADE, related_name="sandbox_sessions")

    sandbox_id = models.CharField(max_length=255, unique=True, help_text="Provider sandbox id (e.g. Modal object id)")
    origin_product = models.CharField(
        max_length=20,
        choices=task_origin_product_choices,
        null=True,
        blank=True,
        help_text="Task origin at provision time, denormalized for per-origin aggregation",
    )
    client_provenance = models.CharField(
        max_length=32,
        choices=task_client_provenance_choices,
        null=True,
        blank=True,
        editable=False,
    )
    prewarmed = models.BooleanField(default=False, help_text="Sandbox was provisioned ahead of any user demand")
    vm_runtime = models.BooleanField(
        default=False, help_text="Modal VM runtime rather than gVisor (billed differently)"
    )
    sandbox_backend = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        help_text="Provider backend (e.g. hogland); NULL for Modal. Hogland's TTL is idle, not absolute",
    )

    # Resource shape at creation, already clamped by SandboxConfig. Limits are what the
    # sandbox may consume — raw usage metrics derive from these; the burstable request
    # floors are recorded for future pricing-policy work only (Modal bills max(request, actual)).
    cpu_cores = models.FloatField(help_text="CPU core limit")
    memory_gb = models.FloatField(help_text="Memory limit in GiB")
    ttl_seconds = models.IntegerField(help_text="Hard TTL after which the provider kills the sandbox")
    burstable = models.BooleanField(default=False)
    cpu_request_cores = models.FloatField(null=True, blank=True, help_text="Reserved CPU floor when burstable")
    memory_request_mb = models.IntegerField(null=True, blank=True, help_text="Reserved memory floor when burstable")

    created_at = models.DateTimeField(default=django_timezone.now, help_text="Sandbox provisioned")
    # Anchored at the Sandbox.create() boundary, not ledger-row insert time: the
    # provider's TTL clock starts there, before repo setup runs and the row is opened.
    ttl_expires_at = models.DateTimeField(help_text="Absolute provider kill deadline (creation boundary + TTL)")
    user_attributed_at = models.DateTimeField(
        null=True, blank=True, help_text="Start of the user-attributable window; NULL while (pre)warm and unclaimed"
    )
    last_user_activity_at = models.DateTimeField(
        null=True, blank=True, help_text="Most recent user message routed to this sandbox's run"
    )
    ended_at = models.DateTimeField(
        null=True, blank=True, help_text="Sandbox destroyed; NULL rows are clamped to ttl_expires_at"
    )
    ended_reason = models.CharField(max_length=20, choices=EndedReason, null=True, blank=True)
    provider_cpu_usage_attribution_usec = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Cumulative provider CPU time sampled when user attribution starts"
    )
    provider_billed_cpu_usage_attribution_usec = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Estimated billed CPU time sampled when user attribution starts"
    )
    provider_cpu_usage_attribution_measured_at = models.DateTimeField(
        null=True, blank=True, help_text="When provider CPU usage was sampled at user attribution"
    )
    provider_cpu_usage_usec = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Cumulative provider CPU time sampled immediately before sandbox cleanup"
    )
    provider_billed_cpu_usage_usec = models.PositiveBigIntegerField(
        null=True, blank=True, help_text="Estimated billed CPU time sampled immediately before sandbox cleanup"
    )
    provider_usage_measured_at = models.DateTimeField(
        null=True, blank=True, help_text="When provider resource usage was sampled"
    )
    compute_settled_at = models.DateTimeField(
        null=True, blank=True, help_text="When the session's compute was settled on the gateway ledger"
    )
    compute_settled_usd = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True, help_text="Compute amount the ledger recorded"
    )
    compute_ledger_entry_id = models.CharField(
        max_length=64, blank=True, default="", help_text="Gateway ledger entry id of the compute debit"
    )
    compute_settle_attempts = models.PositiveIntegerField(
        default=0, help_text="Gateway 200 responses whose body could not be parsed so far"
    )
    compute_settle_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the last reported-spend request was sent; the sweep tries never-attempted rows first",
    )
    compute_settle_conflict_at = models.DateTimeField(
        null=True, blank=True, help_text="When the gateway refused the debit for good; the sweep skips the row"
    )
    compute_settle_error = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text="Last gateway error text; a 400 stays so the sweep can recognise a repeat",
    )
    compute_settle_park_reason = models.CharField(
        max_length=32,
        choices=ComputeSettleParkReason,
        blank=True,
        default="",
        help_text="Why settlement stopped retrying the row; empty while the row is not parked",
    )
    compute_settle_body = models.JSONField(
        default=dict,
        blank=True,
        help_text="Reported-spend body frozen before the first attempt so retries replay it unchanged",
    )

    class Meta:
        db_table = "posthog_task_sandbox_session"
        indexes = [
            # The usage report scans sessions overlapping the period instance-wide:
            # closed recently (ended_at > begin) or open and not yet past their TTL
            # (ended_at IS NULL AND ttl_expires_at > begin) — the partial index keeps
            # rows that never got a close stamp from being re-fetched forever.
            models.Index(fields=["ended_at"], name="sandbox_session_ended_at_idx"),
            models.Index(
                fields=["ttl_expires_at"],
                condition=models.Q(ended_at__isnull=True),
                name="sandbox_session_open_ttl_idx",
            ),
            # For per-team/per-origin re-aggregation once pricing decides which origins bill.
            models.Index(fields=["team", "user_attributed_at"], name="sandbox_session_team_attr_idx"),
            models.Index(
                fields=["ttl_expires_at"],
                condition=models.Q(
                    compute_settled_at__isnull=True,
                    compute_settle_conflict_at__isnull=True,
                    user_attributed_at__isnull=False,
                ),
                name="sandbox_session_settle_ttl_idx",
            ),
            models.Index(
                models.OrderBy(models.F("compute_settle_attempted_at"), nulls_first=True),
                models.F("ended_at"),
                condition=models.Q(
                    compute_settled_at__isnull=True,
                    compute_settle_conflict_at__isnull=True,
                    user_attributed_at__isnull=False,
                ),
                name="sandbox_session_settle_rt_idx",
            ),
        ]

    def __str__(self):
        return f"Sandbox session {self.sandbox_id} for run {self.task_run_id}"


class SandboxSnapshot(UUIDModel):
    """Tracks sandbox snapshots used for sandbox environments in tasks."""

    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETE = "complete", "Complete"
        ERROR = "error", "Error"

    integration = models.ForeignKey(
        Integration,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )

    external_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Snapshot ID from external provider.",
        unique=True,
    )

    repos = ArrayField(
        models.CharField(max_length=255),
        default=list,
        help_text="List of repositories in format 'org/repo'",
    )

    metadata = models.JSONField(default=dict, blank=True, help_text="Additional metadata for the snapshot.")

    status = models.CharField(
        max_length=20,
        choices=Status,
        default=Status.IN_PROGRESS,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_sandbox_snapshot"
        indexes = [
            models.Index(fields=["integration", "status", "-created_at"]),
        ]

    def __str__(self):
        repo_count = len(self.repos)
        return f"Snapshot {self.external_id} ({self.get_status_display()}, {repo_count} repos)"

    def is_complete(self) -> bool:
        return self.status == self.Status.COMPLETE

    def has_repo(self, repo: str) -> bool:
        repo_lower = repo.lower()
        return any(r.lower() == repo_lower for r in self.repos)

    def has_repos(self, repos: list[str]) -> bool:
        return all(self.has_repo(repo) for repo in repos)

    def update_status(self, status: Status):
        self.status = status
        self.save(update_fields=["status"])

    @classmethod
    def get_latest_snapshot_with_repos(
        cls, integration_id: int, required_repos: list[str]
    ) -> Optional["SandboxSnapshot"]:
        snapshots = cls.objects.filter(
            integration_id=integration_id,
            status=cls.Status.COMPLETE,
        ).order_by("-created_at")

        for snapshot in snapshots:
            if snapshot.has_repos(required_repos):
                return snapshot
        return None

    def delete(self, *args, **kwargs):
        if self.external_id:
            from products.tasks.backend.logic.services.sandbox import Sandbox

            if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET") and not settings.TEST:
                try:
                    # Modal-only: hogland runs never create SandboxSnapshot rows today. When
                    # hogland resume snapshots land, this needs a backend branch keyed on the
                    # snapshot's provider rather than the MODAL_TOKEN_* env gate above.
                    Sandbox.delete_snapshot(self.external_id)
                except Exception as e:
                    raise Exception(
                        f"Failed to delete external snapshot {self.external_id}: {str(e)}. "
                        f"The database record has not been deleted."
                    ) from e

        super().delete(*args, **kwargs)


class SandboxEnvironment(ModelActivityMixin, UUIDModel):
    """Configuration for sandbox execution environments including network access and secrets."""

    activity_logging_on_delete = True

    class NetworkAccessLevel(models.TextChoices):
        TRUSTED = "trusted", "Trusted"
        FULL = "full", "Full"
        CUSTOM = "custom", "Custom"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    name = models.CharField(max_length=255)

    network_access_level = models.CharField(
        max_length=20,
        choices=NetworkAccessLevel,
        default=NetworkAccessLevel.FULL,  # NOTE: Default should be TRUSTED once we have an egress proxy in place
    )

    allowed_domains = ArrayField(
        models.CharField(max_length=255),
        default=list,
        blank=True,
        help_text="List of allowed domains for custom network access",
    )

    include_default_domains = models.BooleanField(
        default=False,
        help_text="Whether to include default trusted domains (GitHub, npm, PyPI)",
    )

    repositories = ArrayField(
        models.CharField(max_length=255),
        default=list,
        blank=True,
        help_text="List of repositories this environment applies to (format: org/repo)",
    )

    environment_variables = EncryptedJSONStringField(
        default=dict,
        blank=True,
        null=True,
        help_text="Encrypted environment variables for sandbox execution",
    )

    custom_image = models.ForeignKey(
        "SandboxCustomImage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Custom base image for this environment's sandboxes (Modal VM runtime only)",
    )

    private = models.BooleanField(
        default=True,
        help_text="If true, only the creator can see this environment. Otherwise visible to whole team.",
    )

    internal = models.BooleanField(
        default=False,
        help_text="If true, this environment is for internal use (e.g. signals pipeline) and should not be exposed to end users.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_sandbox_environment"
        indexes = [
            models.Index(fields=["team", "created_by"]),
        ]

    def is_accessible_for_task_creator(self, task_created_by_id: int | None) -> bool:
        if not self.private:
            return True
        return task_created_by_id is not None and self.created_by_id == task_created_by_id

    @classmethod
    def get_accessible_for_task(
        cls,
        *,
        environment_id: str | uuid.UUID,
        team_id: int,
        task_created_by_id: int | None,
    ) -> Optional["SandboxEnvironment"]:
        try:
            environment = cls.objects.filter(id=environment_id, team_id=team_id).first()
        except (ValidationError, ValueError):
            return None
        if environment is None:
            return None
        if not environment.is_accessible_for_task_creator(task_created_by_id):
            return None
        return environment

    def __str__(self):
        return self.name

    @staticmethod
    def is_valid_env_var_key(key: str) -> bool:
        if not key:
            return False
        pattern = r"^[A-Za-z_][A-Za-z0-9_]*$"
        return bool(re.match(pattern, key))

    @staticmethod
    def effective_domains(level: str, allowed_domains: Iterable[str], *, include_default_domains: bool) -> list[str]:
        if level == SandboxEnvironment.NetworkAccessLevel.FULL:
            return []

        if level == SandboxEnvironment.NetworkAccessLevel.TRUSTED:
            return DEFAULT_TRUSTED_DOMAINS.copy()

        if level == SandboxEnvironment.NetworkAccessLevel.CUSTOM:
            domains = list(allowed_domains)
            if include_default_domains:
                for domain in DEFAULT_TRUSTED_DOMAINS:
                    if domain not in domains:
                        domains.append(domain)
            return domains

        return []

    def get_effective_domains(self) -> list[str]:
        return SandboxEnvironment.effective_domains(
            self.network_access_level, self.allowed_domains, include_default_domains=self.include_default_domains
        )


class SandboxCustomImage(ModelActivityMixin, TeamScopedRootMixin):
    """User-defined custom base image for cloud task sandboxes, layered on the VM sandbox base."""

    activity_logging_on_delete = True

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SCANNING = "scanning", "Scanning"
        SCAN_FAILED = "scan_failed", "Scan Failed"
        BUILDING = "building", "Building"
        BUILD_FAILED = "build_failed", "Build Failed"
        READY = "ready", "Ready"
        ARCHIVED = "archived", "Archived"

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    repository = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional 'org/repo' the builder session clones to verify the image can bring up its dependencies.",
    )
    private = models.BooleanField(
        default=False,
        help_text="If true, only the creator can see and use this image. Otherwise visible to the whole team.",
    )

    spec = models.JSONField(default=dict, blank=True, help_text="Declarative image spec (see SandboxImageSpec schema).")
    status = models.CharField(max_length=20, choices=Status, default=Status.DRAFT)
    version = models.PositiveIntegerField(default=0, help_text="Incremented on each successful build.")
    modal_image_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Published Modal named-image reference (name:tag) for the latest successful build.",
    )
    base_image_reference = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Immutable VM base image reference used for the latest successful build.",
    )
    base_image_refresh_reference = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="VM base image reference most recently queued for an automatic refresh.",
    )
    scan_result = models.JSONField(default=dict, blank=True, help_text="Latest security scan verdict and findings.")
    error = models.TextField(blank=True, default="", help_text="Failure detail for scan_failed/build_failed states.")
    build_log = models.TextField(blank=True, default="", help_text="Sanitized tail of the latest Modal build output.")

    builder_task = models.ForeignKey(
        Task,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The image-builder agent task whose conversation produced this image's spec.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posthog_sandbox_custom_image"
        indexes = [
            models.Index(fields=["team", "status", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_status_display()})"

    @property
    def is_ready(self) -> bool:
        return self.status == self.Status.READY and bool(self.modal_image_name)

    @property
    def has_usable_build(self) -> bool:
        return bool(self.modal_image_name) and self.status in (
            self.Status.READY,
            self.Status.SCANNING,
            self.Status.BUILDING,
        )

    def is_accessible_to_user(self, user_id: int | None) -> bool:
        if not self.private:
            return True
        return user_id is not None and self.created_by_id == user_id

    @classmethod
    def get_accessible_for_task(
        cls,
        *,
        image_id: str | uuid.UUID,
        team_id: int,
        task_created_by_id: int | None,
    ) -> Optional["SandboxCustomImage"]:
        try:
            image = cls.objects.for_team(team_id).filter(id=image_id).first()
        except (ValidationError, ValueError):
            return None
        if image is None or not image.is_accessible_to_user(task_created_by_id):
            return None
        return image

    def modal_publish_name(self) -> str:
        # One stable tag per image — Modal has no image-deletion API, so per-version tags would accumulate.
        return f"posthog-sandbox-custom-{self.team_id}-{self.id.hex}:latest"


class DesktopBetaTermsAcceptance(models.Model):
    organization = models.OneToOneField(
        "posthog.Organization", on_delete=models.CASCADE, primary_key=True, db_constraint=False, related_name="+"
    )
    accepted_by_user_id = models.BigIntegerField()
    accepted_at = models.DateTimeField(auto_now_add=True)


# How long a single beacon keeps a device "present" before the row is treated as stale.
# Clients beacon every ~30s; expiring after 60s gives them one missed POST of slack.
TASK_PRESENCE_TTL_SECONDS = 60


class TaskPresence(TeamScopedRootMixin):
    """Per-device 'this user is actively watching this task' beacon.

    Created/refreshed by the desktop and mobile PostHog Desktop clients while a
    task screen is foregrounded. The push fanout consults this table to skip
    devices that are demonstrably already watching the task, so we don't fire
    phantom notifications at a phone while the user is mid-conversation with
    the agent on their laptop.

    Rows are ephemeral (expire after ``TASK_PRESENCE_TTL_SECONDS``). Cleanup is
    lazy: every push fanout filters on ``expires_at > now``, so stale rows are
    ignored automatically. We can layer a periodic sweep on top later if the
    row count ever becomes a problem; for now there's nothing to maintain.
    """

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # `related_name="+"` on every FK so Django doesn't add reverse accessors
    # (`user.task_presences`, etc.). Presence is always queried forward — by
    # (task, user) or by push_token id — and skipping the reverse manager
    # keeps frameworks that walk all reverse relations on related models
    # (notably the User activity-logger) from tripping on this model's
    # fail-closed manager when no team context is set.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+")
    # Identifies the device that's watching. Push fanout joins on this FK to
    # decide which tokens to suppress, and CASCADE means unregistering the push
    # token automatically clears the presence too.
    push_token = models.ForeignKey(
        "posthog.UserPushToken",
        on_delete=models.CASCADE,
        related_name="+",
    )
    last_seen_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "posthog_task_presence"
        constraints = [
            models.UniqueConstraint(
                fields=["task", "push_token"],
                name="task_presence_task_push_token_unique",
            ),
        ]

    def __str__(self):
        return f"Presence: user {self.user_id} on task {self.task_id} via device {self.push_token_id}"


@receiver(post_delete, sender=TaskSession)
def delete_task_session_object(sender: type[TaskSession], instance: TaskSession, **kwargs: Any) -> None:
    if instance.object_storage_key is None:
        return
    object_storage_key = instance.object_storage_key
    task_session_id = str(instance.id)

    def delete_object() -> None:
        try:
            object_storage.delete(object_storage_key)
        except Exception as error:
            logger.warning(
                "task_session.failed_to_delete_object",
                task_session_id=task_session_id,
                object_storage_key=object_storage_key,
                error=str(error),
            )

    transaction.on_commit(delete_object)


# A write to one of these means the agent did something a reader would call activity. Writes to
# anything else a run carries (branch, model, its sandbox session) are bookkeeping, and bumping
# on them would float an idle session to the top with nothing new to read.
RUN_ACTIVITY_FIELDS = frozenset({"status", "stage", "output", "artifacts", "completed_at", "error_message"})


@receiver(post_save, sender=TaskRun)
def bump_task_activity_on_run(sender, instance: TaskRun, created: bool, update_fields=None, **kwargs) -> None:
    # A signal rather than calls at each transition because runs are written from the API, the
    # webhook handlers, the sandbox relay, and several Temporal activities, and one path forgetting
    # to bump would silently leave a live session reading as idle.
    if not created and update_fields is not None and not (RUN_ACTIVITY_FIELDS & set(update_fields)):
        return
    team_id, task_id, at = instance.team_id, instance.task_id, django_timezone.now()
    transaction.on_commit(lambda: bump_task_activity(team_id=team_id, task_id=task_id, at=at))


class TeamTasksConfig(models.Model):
    """Team-level tasks settings (Team extension model, singleton per team).

    Read at run creation time to fill in AI run defaults when a run is created
    without an explicit runtime selection. Rows are keyed on the canonical
    (project root) team — callers must normalize environment team ids first.
    """

    # db_constraint=False: adding an FK constraint to the hot posthog_team table takes a
    # SHARE ROW EXCLUSIVE lock on it; app-level integrity is enough here.
    team = models.OneToOneField(Team, on_delete=models.CASCADE, primary_key=True, related_name="+", db_constraint=False)
    # {"runtime_adapter": str, "model": str, "reasoning_effort": str} — keys absent when unset.
    # Same shape as SlackSettings.ai_preferences; validated as a whole triple on write
    # (see logic/services/ai_run_defaults.py).
    ai_run_preferences = models.JSONField(null=True, blank=True)
    agent_instructions = models.TextField(blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"TeamTasksConfig(team={self.team_id})"


class UserTasksConfig(TeamScopedRootMixin):
    """Per-(user, team) tasks settings; overrides `TeamTasksConfig` wholesale where set."""

    # nosemgrep: prefer-uuid7-django-pk -- mirrors sibling task models in this app
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # db_constraint=False on the team/user FKs: adding an FK constraint to those hot tables
    # takes a SHARE ROW EXCLUSIVE lock on them; app-level integrity is enough here.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    # Same shape and validation as TeamTasksConfig.ai_run_preferences.
    ai_run_preferences = models.JSONField(null=True, blank=True)
    agent_instructions = models.TextField(blank=True, default="", db_default="")
    task_defaults = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "user"], name="user_tasks_config_team_user_unique"),
        ]

    def __str__(self):
        return f"UserTasksConfig(team={self.team_id}, user={self.user_id})"


@receiver(post_save, sender=TaskRun)
def track_task_run_completion(sender, instance: TaskRun, created: bool, **kwargs):
    try:
        if (
            not created
            and instance.status == TaskRun.Status.COMPLETED
            and instance.output
            and instance.task.json_schema
        ):
            instance.track_structured_result()
    except Exception as e:
        logger.warning(
            "task_run.track_task_run_completion_failed",
            task_run_id=str(instance.id),
            error=str(e),
        )
