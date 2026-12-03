import json
import uuid
import logging
import builtins
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from typing import Any, TypeVar, cast

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, connection, models, transaction
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import MD5, Lower, Upper
from django.utils import timezone
from django.utils.functional import Promise

from asgiref.sync import async_to_sync
from pydantic import BaseModel, ValidationError

from posthog.dataclasses import frozen
from posthog.migration_helpers import deprecate_field
from posthog.models.activity_logging.model_activity import ModelActivityMixin
from posthog.models.scoping.manager import EnvironmentScopedManager
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import (
    ArtefactContent,
    ArtefactContentValidationError,
    ChannelAssignment,
    Dismissal,
    LogArtefactContent,
    RelatedTo,
    ReportLink,
    ReviewerEdit,
    ReviewerProposal,
    SignalFinding,
    StatusArtefactContent,
    SuggestedReviewers,
    TaskRunArtefact,
    artefact_type_for,
    artefact_type_for_model,
    parse_artefact_content,
    task_run_identifier_for_legacy_relationship,
)
from products.signals.backend.enums import (
    ReportLinkKind,
    ReportLinkWritePath,
    SignalSourceProduct,
    SignalSourceType,
    signal_source_product_choices,
)
from products.signals.backend.filter_catalog import (
    SignalFilterCatalogVersion as SignalFilterCatalogVersion,
    SignalFilterSourceDefinition as SignalFilterSourceDefinition,
)
from products.signals.backend.filter_state import SignalSourceFilterState as SignalSourceFilterState
from products.signals.backend.implementation_authorization import ImplementationAuthorization
from products.signals.backend.rated_usage_models import SignalRatedUsage as SignalRatedUsage
from products.signals.backend.report_checks import MAX_CHECK_TITLE_LENGTH
from products.signals.backend.report_monitoring_aggregation import MonitoringAggregation
from products.signals.backend.trial.models import (  # noqa: F401 -- register Signals' durable trial ledger
    SignalTrialGrant,
)

logger = logging.getLogger(__name__)


class SignalActorKind(models.TextChoices):
    USER = "user", "User"
    TASK = "task", "Task"
    AGENT = "agent", "Agent"
    SYSTEM = "system", "System"


class SignalReportWorkState(models.TextChoices):
    UNCLAIMED = "unclaimed", "Unclaimed"
    WORKING = "working", "Working"
    IN_REVIEW = "in_review", "In review"
    DONE = "done", "Done"


class SignalReportSuppressionSource(models.TextChoices):
    # Who or what took a suppressed report out of the inbox, derived from its artefacts. Only
    # DISMISSED means someone chose it; the rest are verdicts nobody has reviewed yet.
    DISMISSED = "dismissed", "Dismissed"
    SAFETY_JUDGE = "safety_judge", "Safety judge"
    NOT_ACTIONABLE = "not_actionable", "Not actionable"
    SYSTEM = "system", "System"


def signal_source_type_choices() -> list[tuple[str, str | Promise]]:
    # Callable so growing the enum doesn't generate a no-op migration.
    return list(SignalSourceConfig.SourceType.choices)


class SignalSourceConfig(ModelActivityMixin, UUIDModel):
    # Source-product taxonomy is owned by products.signals.backend.enums (the same StrEnum the payload
    # contracts and frontend codegen use). Aliased here so `SignalSourceConfig.SourceProduct.X` keeps
    # working; choices are frozen-equivalent to the prior nested TextChoices, so no migration is needed.
    SourceProduct = SignalSourceProduct

    # Source-type choices are intentionally a *subset* of the full SignalSourceType taxonomy: only the
    # types that carry a per-team config row live here. session_problem and alert_firing gate through another config.
    # evaluation is retired, and stays in the taxonomy only so old signals still resolve to a label.
    # Every source_type the emission registry emits must appear here, or enabling that source 400s.
    class SourceType(models.TextChoices):
        SESSION_ANALYSIS_CLUSTER = "session_analysis_cluster", "Session analysis cluster"
        EVALUATION_REPORT = "evaluation_report", "Evaluation report"
        ISSUE = "issue", "Issue"
        TICKET = "ticket", "Ticket"
        ISSUE_CREATED = "issue_created", "Issue created"
        ISSUE_REOPENED = "issue_reopened", "Issue reopened"
        ISSUE_SPIKING = "issue_spiking", "Issue spiking"
        CROSS_SOURCE_ISSUE = "cross_source_issue", "Cross source issue"
        ALERT_STATE_CHANGE = "alert_state_change", "Alert state change"
        HEALTH_ISSUE = "health_issue", "Health issue"
        ENDPOINT_EXECUTION_FAILED = "endpoint_execution_failed", "Endpoint execution failed"
        ENDPOINT_BREAKDOWN_LIMIT_EXCEEDED = "endpoint_breakdown_limit_exceeded", "Endpoint breakdown limit exceeded"
        SCANNER_FINDING = "scanner_finding", "Scanner finding"
        ANOMALY_INVESTIGATION = "anomaly_investigation", "Anomaly investigation"
        FEEDBACK = "feedback", "Feedback"
        REVIEW = "review", "Review"
        CI_FLAKY_CHECK = "ci_flaky_check", "CI flaky check"
        CI_BROKEN_DEFAULT_BRANCH = "ci_broken_default_branch", "CI broken default branch"
        CI_DURATION_REGRESSION = "ci_duration_regression", "CI duration regression"
        SEARCH_OPPORTUNITY = "search_opportunity", "Search opportunity"
        INCIDENT = "incident", "Incident"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    source_product = models.CharField(max_length=100, choices=signal_source_product_choices)
    source_type = models.CharField(max_length=100, choices=signal_source_type_choices)
    enabled = models.BooleanField(default=True)
    config = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    @classmethod
    def config_source_type(cls, source_product: str, source_type: str) -> str:
        """The `source_type` of the row that configures a signal, which another type can own."""
        # Session problem signals are emitted as part of session analysis,
        # so they're gated by the pre-existing session_analysis_cluster config
        if source_product == cls.SourceProduct.SESSION_REPLAY and source_type == "session_problem":
            return cls.SourceType.SESSION_ANALYSIS_CLUSTER

        # Firing alerts are a scope of the product analytics source, so they share its row and toggle.
        if source_product == cls.SourceProduct.ANALYTICS and source_type == SignalSourceType.ALERT_FIRING:
            return cls.SourceType.ANOMALY_INVESTIGATION

        return source_type

    @classmethod
    def is_source_enabled(cls, team_id: int, source_product: str, source_type: str) -> bool:
        """Check whether a given signal source is enabled for a team.

        Scout findings are on by default (see below). For everything else, the team must have a
        SignalSourceConfig row with enabled=True.
        """
        # Replay Vision scanners are self-authorizing: the scanner's `emits_signals` flag is the
        # per-source config, so there's no separate SignalSourceConfig row to gate against.
        if source_product == cls.SourceProduct.REPLAY_VISION and source_type == cls.SourceType.SCANNER_FINDING:
            return True

        # Verification emits these internal signals without a source config. The team's authored
        # checks supply the opt-in; Monitoring requests also enforce their rollout gate.
        if source_product == cls.SourceProduct.SIGNALS_CHECK and source_type in {
            SignalSourceType.CHECK_FAILED,
            SignalSourceType.MONITORING_UNRESOLVED,
        }:
            return True

        # Scout findings surface to the inbox by default — the team-level toggle was retired from the
        # UI, so this gate is fail-open: absence of a row means on. A team can still opt out via the
        # MCP/API by writing an explicit disabled row, which this honors.
        if source_product == cls.SourceProduct.SIGNALS_SCOUT and source_type == cls.SourceType.CROSS_SOURCE_ISSUE:
            return not cls.objects.filter(
                team_id=team_id,
                source_product=source_product,
                source_type=source_type,
                enabled=False,
            ).exists()

        return cls.objects.filter(
            team_id=team_id,
            source_product=source_product,
            source_type=cls.config_source_type(source_product, source_type),
            enabled=True,
        ).exists()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "source_product", "source_type"], name="unique_team_source_product_type"
            )
        ]


class AutonomyPriority(models.TextChoices):
    P0 = "P0", "P0"
    P1 = "P1", "P1"
    P2 = "P2", "P2"
    P3 = "P3", "P3"
    P4 = "P4", "P4"


class InboxOnboardingSetupMode(models.TextChoices):
    QUICK = "quick", "Quick"
    GUIDED = "guided", "Guided"


# What GitHub accepts as a label name. Duplicated from the GitHub client rather than imported,
# because that module pulls the HTTP stack in and this one is loaded on every Django start.
GITHUB_LABEL_NAME_MAX_LENGTH = 50

# The `(product, type)` a claim records for the claiming task (`report_assignments._associate_task_with_claim`).
_CLAIM_TASK_RUN_IDENTIFIER = ("tasks", "agent_run")


class SignalFirstReportNotification(UUIDModel):
    # Activation and report visibility belong to the environment, so the recipient must not be canonicalized to its parent.
    objects = EnvironmentScopedManager()

    team = models.OneToOneField("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    activated_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, related_name="+", db_constraint=False
    )
    activated_at = models.DateTimeField(auto_now_add=True)
    report = models.ForeignKey("signals.SignalReport", on_delete=models.SET_NULL, null=True, blank=True)
    message_data = models.JSONField(default=dict, db_default={})
    send_started_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    message_id = models.CharField(max_length=200, null=True, blank=True)
    last_error = models.CharField(max_length=50, default="", db_default="", blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["id"],
                condition=models.Q(queued_at__isnull=True, cancelled_at__isnull=True, send_started_at__isnull=True),
                name="signals_first_report_pending",
            )
        ]


class SignalTeamConfig(ModelActivityMixin, UUIDModel):
    team = models.OneToOneField(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_team_config",
    )
    # Master switch for autonomous inbox PRs. Null means the team never set it (autostart stays on
    # by default); only an explicit False disables it, leaving reports to still generate and notify
    # while the team reviews and opens PRs manually.
    autostart_enabled = models.BooleanField(null=True, blank=True)
    onboarding = models.JSONField(null=True, blank=True)
    default_autostart_priority = models.CharField(max_length=2, choices=AutonomyPriority, default=AutonomyPriority.P4)
    default_slack_notification_channel = models.CharField(max_length=255, null=True, blank=True)
    default_slack_notification_min_priority = models.CharField(
        max_length=2, choices=AutonomyPriority, null=True, blank=True
    )
    # The workspace that owns the channel. A team can connect several Slack workspaces, and a channel
    # id from one of them fails in every other. Null on rows saved before the binding existed.
    # A plain id rather than a foreign key, so readers treat an id of a deleted workspace as unbound.
    default_slack_notification_integration_id = models.BigIntegerField(null=True, blank=True)
    autostart_base_branches = models.JSONField(default=dict, blank=True)
    scout_instructions = models.TextField(null=True, blank=True)
    research_instructions = models.TextField(null=True, blank=True)
    implementation_instructions = models.TextField(null=True, blank=True)
    scout_custom_image_id = models.UUIDField(null=True, blank=True)
    research_custom_image_id = models.UUIDField(null=True, blank=True)
    implementation_custom_image_id = models.UUIDField(null=True, blank=True)
    # Daily cap on reports surfacing to the inbox, counted against SignalReport.first_visible_at
    # within the project-timezone day. Once reached, the whole generation pipeline pauses until
    # local midnight (see daily_limit.py). Null means unlimited.
    max_reports_per_day = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    # Tracker issue per self-driving PR (see tracker_issues.py). The integration is the switch:
    # null means the team does not want tracker issues, so there is no separate boolean that can
    # disagree with the target. `issue_tracking_config` holds the provider target, for example
    # {"team_id": ...} for Linear or {"repository": ...} for GitHub.
    issue_tracking_integration = models.ForeignKey(
        "posthog.Integration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    issue_tracking_config = models.JSONField(default=dict, db_default={}, blank=True)
    # Off by default, because a ready pull request runs the full CI matrix on every push, which is
    # runner spend a team has to choose. Read only for a reviewer with no preference of their own.
    default_open_pull_request_ready = models.BooleanField(default=False, db_default=False)
    # Comment back on a GitHub issue that raised a report, pointing at the report (see
    # github_writeback.py). Off by default, because the comment is public on the issue thread and
    # tells everybody watching it that we are working on it, which is a team's call to make.
    github_issue_writeback_enabled = models.BooleanField(default=False, db_default=False)
    # Label every self-driving pull request, so GitHub search, saved searches, and notification
    # rules can separate them from the rest of the shared bot identity's pull requests (see
    # pull_request_label.py). Off by default, because the label lands on a repository the team
    # shares with everybody. A null or blank name falls back to DEFAULT_PULL_REQUEST_LABEL.
    pull_request_label_enabled = models.BooleanField(default=False, db_default=False)
    pull_request_label = models.CharField(max_length=GITHUB_LABEL_NAME_MAX_LENGTH, null=True, blank=True)
    # Lowercased "organization/repository" names that implementation tasks may also read and write,
    # for example an assets repository a PR uploads screenshots to. They widen the run's GitHub token
    # only. The run never clones them, and the PR target stays the selected repository.
    implementation_repositories = models.JSONField(default=list, db_default=[], blank=True)
    # Opt-out of anomaly scoring (see anomaly_scores/queue.py). The `anomaly-scoring` flag payload
    # still decides which projects are enrolled, so turning this on cannot enroll a project.
    anomaly_scoring_enabled = models.BooleanField(default=True, db_default=True)
    # Days without activity before the inactivity sweep closes a report, and 0 for never. Null means
    # the team never chose, which `auto_close_after_days` in report_auto_close.py resolves.
    auto_close_inactive_reports_after_days = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal team config"
        verbose_name_plural = "Signal team configs"

    def base_branch_for(self, repository: str | None) -> str | None:
        """Configured base branch for ``repository`` ("organization/repository"), if any.

        Keys are stored lowercased by the serializer, so the lookup lowercases to match.
        Every path that opens a self-driving pull request resolves through here, so that
        auto-start and the inbox "Create PR" button cannot disagree on the branch.
        """
        if not repository or not isinstance(self.autostart_base_branches, dict):
            return None
        return self.autostart_base_branches.get(repository.lower()) or None


UNCHOSEN_AUTOSTART_PRIORITY = AutonomyPriority.P2


def effective_autostart_priority(config: SignalTeamConfig | None) -> AutonomyPriority:
    """The project threshold that auto-start applies.

    A project with no row, or with a null PR switch and the P4 column default, never chose a
    threshold, so it gets `UNCHOSEN_AUTOSTART_PRIORITY`. P4 opens a PR for every report priority,
    which nobody chose for these projects. A null switch with any other value keeps that value,
    because a row only holds another value after a write.
    """
    if config is None:
        return UNCHOSEN_AUTOSTART_PRIORITY
    if config.autostart_enabled is None and config.default_autostart_priority == AutonomyPriority.P4:
        return UNCHOSEN_AUTOSTART_PRIORITY
    return AutonomyPriority(config.default_autostart_priority)


class SignalUserAutonomyConfig(UUIDModel):
    user = models.OneToOneField("posthog.User", on_delete=models.CASCADE, related_name="signal_autonomy_config")
    autostart_priority = models.CharField(max_length=2, choices=AutonomyPriority, null=True, blank=True)
    # Slack notifications for new inbox items where the user is a suggested reviewer.
    # All three fields are required together; a config row with any of them null
    # disables notifications. Integration is team-scoped, so notifications are
    # scoped to a single team via the integration's team.
    slack_notification_integration = models.ForeignKey(
        "posthog.Integration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    slack_notification_channel = models.CharField(max_length=255, null=True, blank=True)
    # When set, only reports at or above this priority (P0 highest) notify.
    # When null, every prioritized report notifies. A report with no priority then
    # notifies only on the reviewer-added path (see slack_inbox_notifications).
    slack_notification_min_priority = models.CharField(max_length=2, choices=AutonomyPriority, null=True, blank=True)
    # Off by default because assignment is visible to everyone on the pull request, so a reviewer
    # has to ask for it rather than be volunteered.
    github_assign_on_pull_request = models.BooleanField(default=False, db_default=False)
    # Null follows `SignalTeamConfig.default_open_pull_request_ready`, because the right answer
    # differs per person: a reviewer who reads their inbox pull requests anyway gains nothing from
    # the draft state and pays a round trip for it.
    github_open_pull_request_ready = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal user autonomy config"
        verbose_name_plural = "Signal user autonomy configs"


# What a summary run adds to `signal_count` when it stamps `signals_at_run` on the way into
# `in_progress`, so the report does not re-promote on the first few signals that land during the
# run. `SignalReport.researched_signal_count` subtracts it to recover the count a run started on.
SIGNALS_AT_RUN_INCREMENT = 3

# How many times a scout may rewrite one report's title or summary and still earn a replacement
# pull request, and how many revalidation notes a report keeps as separate entries before they
# collapse into a count. Both bound the same thing: a scout runs on its own schedule, so nothing
# about a report going quiet stops it writing to that report.
MAX_SCOUT_CONTENT_REVISIONS = 4
MAX_SCOUT_REPORT_NOTES = 4


class InvalidStatusTransition(Exception):
    def __init__(self, from_status: str, to_status: str):
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(f"Cannot transition from {from_status} to {to_status}")


def scout_lists_reports_in_inbox(output_destinations: object) -> bool:
    """Whether a scout with these output destinations lists its reports in the shared inbox.

    Only an explicit `inbox: false` opts out, so configs written before the key existed keep
    listing their reports.
    """
    return not (isinstance(output_destinations, dict) and output_destinations.get("inbox") is False)


class SignalReport(UUIDModel):
    class Status(models.TextChoices):
        POTENTIAL = "potential"
        CANDIDATE = "candidate"
        IN_PROGRESS = "in_progress"
        PENDING_INPUT = "pending_input"
        READY = "ready"
        MONITORING = "monitoring"
        RESOLVED = "resolved"
        CLOSED = "closed", "Closed"
        FAILED = "failed"
        DELETED = "deleted"
        SUPPRESSED = "suppressed"

    class BillingExemptReason(models.TextChoices):
        POSTHOG_HEALTH_CHECK = "posthog_health_check", "PostHog health check"
        POSTHOG_ONBOARDING = "posthog_onboarding", "PostHog onboarding"
        POSTHOG_SYSTEM = "posthog_system", "PostHog system"

    # Bounds on `tags`, the same as scout finding and task tags.
    MAX_TAGS = 10
    MAX_TAG_LENGTH = 50

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    triggering_signal_id = models.UUIDField(null=True, blank=True)
    pending_triggering_signal_id = models.UUIDField(null=True, blank=True)
    researching_signal_count = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status, default=Status.POTENTIAL)
    # System billing exemption: non-null means this report's implementation PRs must never be
    # charged (PostHog-system origins, e.g. health-check scout findings). Prospective-only —
    # set via `billing.mark_report_billing_exempt` while no billable PR run exists, and never
    # flipped afterwards, so no usage report can observe the value changing. Null = billable.
    billing_exempt_reason = models.CharField(max_length=30, choices=BillingExemptReason, null=True, blank=True)
    self_driving_funding = models.JSONField(null=True, blank=True)
    # The status held immediately before the report was suppressed (archived). Lets "restore"
    # return the report to where it was instead of always dropping it back to POTENTIAL.
    # Null for reports that were never suppressed (and cleared again on restore).
    status_before_suppression = models.CharField(max_length=20, choices=Status, null=True, blank=True)

    total_weight = models.FloatField(default=0.0)
    signal_count = models.IntegerField(default=0)

    # Forward-looking promotion threshold: a potential report only promotes when signal_count >= this.
    # Incremented each summary run to prevent re-promoting on every signal.
    # The snooze action sets it to signal_count + N to delay re-promotion by N signals.
    signals_at_run = models.IntegerField(default=0)
    # How many times the summary workflow has run for this report (incremented on each CANDIDATE -> IN_PROGRESS).
    run_count = models.IntegerField(default=0)
    # The cumulative signal count the last *completed* research pass covered, and the only input to
    # when the next pass runs (see next_research_bucket). Written when a run reaches READY, not when
    # it starts, so a run that pauses on the quota gate before researching anything costs the report
    # nothing. Null means no completed pass has recorded it, which covers reports researched before
    # the column existed; read `researched_signal_count`, which reconstructs it from `signals_at_run`.
    signals_researched = models.IntegerField(null=True, blank=True)
    # The research pass whose summary the report's current implementation PR was built from. A later
    # pass may supersede that PR, but only once: auto-start creates a replacement only when
    # `run_count` has moved past this, which is what stops one decision opening two pull requests.
    # Null for reports implemented before superseding existed — safe, because those reports also have
    # no `implementation_decision` artefact and the supersede path requires one.
    implemented_at_run_count = models.IntegerField(null=True, blank=True)
    # How many times a scout has rewritten this report's title or summary. Its own counter rather
    # than `run_count`, which feeds Temporal workflow IDs and must never gain a second producer.
    # Only a real diff counts, so a scout restating what the report already says does not tick it.
    content_revision_count = models.IntegerField(null=True, blank=True)
    # The revision the report's current implementation PR was built from, the scout-side twin of
    # `implemented_at_run_count`. Null for reports implemented before scout superseding existed.
    implemented_at_revision_count = models.IntegerField(null=True, blank=True)
    # How many explicit corroborations a scout has appended. The first `MAX_SCOUT_REPORT_NOTES`
    # land as entries in the work log and the rest live
    # only as this count, which the inbox renders as one line instead of a wall of near-identical
    # entries.
    corroboration_count = models.IntegerField(null=True, blank=True)

    # LLM-generated during signal matching
    title = models.TextField(null=True, blank=True)
    summary = models.TextField(null=True, blank=True)
    error = models.TextField(null=True, blank=True)
    startup_failure = models.JSONField(null=True, blank=True)
    # The charts this report currently shows, each a `ReportChart` (see report_charts.py). Part of
    # the report's content rather than its artefact log: a chart illustrates the summary, so it is
    # replaced with the summary rather than accumulating versions beside it. `summary` places one
    # with a `[label](chart:<chart_id>)` link; the rest render below the prose.
    # `db_default` alongside `default`: a callable default is Python-only, so without it the column
    # lands NOT NULL with no Postgres default and any insert from a pre-deploy worker — which omits
    # the column it doesn't know about — fails until the rollout finishes.
    charts = models.JSONField(default=list, db_default=[], blank=True)
    # Typed impact measurements (see report_metrics.py). Definitions and optional saved
    # snapshots live here; their longitudinal data stays in the analytics query engine. A snapshot
    # is refreshed only when a person opens the inbox or the report (report_metric_refresh.py), so
    # a report nobody looks at costs no queries.
    # `db_default` keeps inserts from pre-deploy workers valid during a rolling rollout.
    metrics = models.JSONField(default=list, db_default=[], blank=True)
    # Questions this report suggests its reader ask AI about it, each a plain string (see
    # report_prompts.py). Content rather than log for the same reason `charts` is: a question is
    # written against the summary it sits under, so a rewrite of that summary replaces it instead of
    # leaving a stale question beside fresh prose. The inbox offers them above the "Ask AI" box.
    # `db_default` alongside `default` for the reason spelled out on `charts`.
    suggested_prompts = models.JSONField(default=list, db_default=[], blank=True)
    # Free-form slug tags (lowercase kebab-case) for grouping and filtering reports. Writers
    # normalize and cap them through report_tags.py, which also holds the lifecycle rules. `db_default` for the reason spelled out on `charts`.
    tags = ArrayField(models.CharField(max_length=MAX_TAG_LENGTH), default=list, db_default=[], blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    promoted_at = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    monitoring_started_at = models.DateTimeField(null=True, blank=True)
    # When Monitoring ended in Resolved or Closed. Archiving only pauses Monitoring, so it leaves this unset,
    # and reopening clears it with `monitoring_started_at`. Lets the inbox list reports that left Monitoring recently.
    monitoring_ended_at = models.DateTimeField(null=True, blank=True)
    # When the report first became user-visible (entered READY, PENDING_INPUT, or FAILED, the statuses the
    # inbox lists). Set once and never cleared, so re-research and suppress/restore cycles don't
    # recount it against SignalTeamConfig.max_reports_per_day. Null for reports that predate the
    # field or never surfaced.
    first_visible_at = models.DateTimeField(null=True, blank=True)
    # When the report's inbox notification was dispatched. A report notifies once, ever: research
    # settles every time a new signal carries the report to its next bucket, and each settle starts
    # the notification workflow again, so without this a report re-notified per research pass. Set
    # once and never cleared, so it survives past Temporal's history retention window — a workflow
    # ID de-duplication would not. Null for reports that never notified or predate the field.
    inbox_notified_at = models.DateTimeField(null=True, blank=True)

    # The emit key of the scout `emit_report` call that authored this report. An emission can take
    # minutes, so the caller can time out at a proxy while the request keeps running here, and the
    # key is what makes the retry that follows return this report instead of authoring a second one.
    scout_idempotency_key = models.CharField(max_length=255, null=True, blank=True)

    # A project member filed this report through the report API rather than a scout or the pipeline.
    # Automatic start never runs for it, on creation or on any later re-evaluation, because the
    # create endpoint needs only `inbox:write` while an implementation run acts on the text. The
    # flag carries the gate, so deleting the user behind `created_by` does not reopen it.
    user_authored = models.BooleanField(default=False, db_default=False)
    # No field index: `signals_report_created_by` leads with this column and serves the user-delete lookup too.
    created_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        db_index=False,
        related_name="+",
    )

    # Video segment clustering fields
    cluster_centroid = deprecate_field(
        ArrayField(
            base_field=models.FloatField(),
            blank=True,
            null=True,
            help_text="Embedding centroid for this report's video segment cluster",
        )
    )
    cluster_centroid_updated_at = deprecate_field(models.DateTimeField(blank=True, null=True))
    # Deprecated - unused
    relevant_user_count = deprecate_field(models.IntegerField(blank=True, null=True))

    # Cached from the newest `actionability_judgment` artefact so the inbox list can sort and filter
    # on a column instead of casting artefact JSON for every report in the team. Receivers in
    # receivers.py keep them current. NULL means the report has no parseable judgment.
    latest_actionability = models.CharField(max_length=30, null=True, blank=True)
    latest_already_addressed = models.BooleanField(null=True, blank=True)

    # These fields keep inbox ordering on the report table. Artefact receivers and the ranking
    # sweep update them without changing `updated_at`.
    priority_sort_rank = models.PositiveSmallIntegerField(
        default=len(AutonomyPriority.values), db_default=len(AutonomyPriority.values)
    )
    ranking_scores = models.JSONField(null=True, blank=True)
    ranking_open_score = models.FloatField(null=True, blank=True)
    ranking_action_score = models.FloatField(null=True, blank=True)
    ranking_fix_score = models.FloatField(null=True, blank=True)
    ranking_open_lift = models.FloatField(null=True, blank=True)
    ranking_action_lift = models.FloatField(null=True, blank=True)
    ranking_fix_lift = models.FloatField(null=True, blank=True)

    # Cached from `implementation_pr_report_filter`, with and without `active_only`, so the inbox
    # filters on a column instead of evaluating five link subqueries for every report.
    # implementation_pr_cache.py keeps them current.
    has_implementation_pr = models.BooleanField(default=False, db_default=False)
    has_active_implementation_pr = models.BooleanField(default=False, db_default=False)

    class Meta:
        indexes = [
            models.Index(fields=["team", "status", "promoted_at"]),
            models.Index(fields=["team", "created_at"]),
            models.Index(fields=["team", "priority_sort_rank"], name="signals_rpt_team_priority"),
            models.Index(
                "team", models.F("ranking_open_score").desc(nulls_last=True), name="signals_rpt_team_rank_open"
            ),
            models.Index(
                "team", models.F("ranking_action_score").desc(nulls_last=True), name="signals_rpt_team_rank_action"
            ),
            models.Index("team", models.F("ranking_fix_score").desc(nulls_last=True), name="signals_rpt_team_rank_fix"),
            # Back the inbox list ordered by `-updated_at`. The view appends `id` as a tie-breaker.
            models.Index(fields=["team", "-updated_at", "id"], name="signals_report_team_updated"),
            # Back the inbox actionability views and the first-report lookup. Both filter on status and
            # actionability, and the first-report lookup reads the matches in `first_visible_at` order.
            models.Index(
                fields=["team", "status", "latest_actionability", "first_visible_at"],
                name="signals_report_actionability",
            ),
            # Partial: the daily-limit gate only ever counts stamped rows for one team and day.
            models.Index(
                fields=["team", "first_visible_at"],
                condition=models.Q(first_visible_at__isnull=False),
                name="signals_report_first_visible",
            ),
            # Partial: the stuck-research sweep reads IN_PROGRESS reports across all teams by run start.
            models.Index(
                fields=["last_run_at"],
                condition=models.Q(status="in_progress"),
                name="signals_report_in_progress",
            ),
            models.Index(
                fields=["team", "monitoring_ended_at"],
                condition=models.Q(monitoring_ended_at__isnull=False, status__in=["resolved", "closed"]),
                name="signals_report_monitoring_end",
            ),
            # Partial: the per-user daily create cap counts one member's reports from the start of the day.
            models.Index(
                fields=["created_by", "created_at"],
                condition=models.Q(created_by__isnull=False),
                name="signals_report_created_by",
            ),
            # Back the inbox `search` filter. On UPPER(...) because icontains compiles to
            # UPPER(col) LIKE UPPER(pattern) on Postgres. Direct updates avoid pending-list
            # merges that make one insert absorb the batched GIN maintenance of earlier writes.
            GinIndex(
                OpClass(Upper("title"), name="gin_trgm_ops"),
                name="signals_report_title_trgm",
                fastupdate=False,
            ),
            GinIndex(
                OpClass(Upper("summary"), name="gin_trgm_ops"),
                name="signals_report_summary_trgm",
                fastupdate=False,
            ),
        ]
        constraints = [
            # The barrier itself, not a lookup aid: two emits racing on one key both reach the
            # insert, and Postgres is what lets exactly one through.
            models.UniqueConstraint(
                fields=["team", "scout_idempotency_key"],
                condition=models.Q(scout_idempotency_key__isnull=False),
                name="signals_report_scout_idem_key",
            ),
        ]

    @property
    def researched_signal_count(self) -> int:
        """The cumulative signal count the last completed research pass covered.

        `signals_researched` is null until a run reaches READY under code that writes it, so a report
        researched before the column existed is read back from `signals_at_run`: every run stamps it
        as the starting count plus `SIGNALS_AT_RUN_INCREMENT`, and a READY report always carries a
        run's stamp rather than a snooze's, because a snooze moves the report to POTENTIAL and only
        another run returns it to READY. The next completed pass writes the column and retires the
        reconstruction for that report.
        """
        if self.signals_researched is not None:
            return self.signals_researched
        return max(self.signals_at_run - SIGNALS_AT_RUN_INCREMENT, 0)

    def selected_repository(self) -> str | None:
        """The repository the report's research selected, from the latest repo_selection artefact."""
        content = (
            self.artefacts.filter(type=SignalReportArtefact.ArtefactType.REPO_SELECTION)
            .order_by("-created_at")
            .values_list("content", flat=True)
            .first()
        )
        try:
            data = json.loads(content or "")
        except (TypeError, ValueError):
            return None
        repository = data.get("repository") if isinstance(data, dict) else None
        return repository.strip() if isinstance(repository, str) and repository.strip() else None

    def _monitoring_enabled(self) -> bool:
        from products.signals.backend.report_content_gates import (
            team_report_monitoring_enabled,  # noqa: PLC0415 - keeps the flag client off model startup
        )

        return team_report_monitoring_enabled(self.team_id)

    @property
    def effective_status(self) -> "SignalReport.Status":
        if self.status == self.Status.MONITORING and not self._monitoring_enabled():
            return self.Status.RESOLVED
        return self.Status(self.status)

    def transition_to(
        self,
        new_status: "SignalReport.Status",
        *,
        snooze_for: int | None = None,
        signals_at_run_increment: int | None = None,
        reset_weight: bool = False,
        title: str | None = None,
        summary: str | None = None,
        error: str | None = None,
        monitoring_started_at: datetime | None = None,
    ) -> list[str]:
        """
        Validate and apply a status transition with side effects.
        Returns the list of fields that were modified.

        Raises InvalidStatusTransition if the transition is not allowed.
        Does NOT call .save().
        """
        S = self.Status
        updated_fields: set[str] = set()
        current_status = self.effective_status
        if new_status == S.MONITORING and not self._monitoring_enabled():
            raise InvalidStatusTransition(self.status, new_status)

        match (current_status, new_status):
            case (S.READY | S.PENDING_INPUT | S.FAILED, S.MONITORING):
                if monitoring_started_at is None or timezone.is_naive(monitoring_started_at):
                    raise ValueError("An aware implementation-complete timestamp is required to enter Monitoring.")
                self.monitoring_started_at = monitoring_started_at
                self.monitoring_ended_at = None
                updated_fields.update(["monitoring_started_at", "monitoring_ended_at"])

            case (S.MONITORING, S.MONITORING):
                if self.monitoring_started_at is None:
                    raise ValueError("The current Monitoring period has no implementation-complete timestamp.")
                return []

            case (S.SUPPRESSED, S.MONITORING):
                if self.status_before_suppression != S.MONITORING or self.monitoring_started_at is None:
                    raise InvalidStatusTransition(self.status, new_status)
                self.status_before_suppression = None
                updated_fields.add("status_before_suppression")

            case (S.MONITORING, S.RESOLVED | S.READY | S.CLOSED):
                if new_status != S.READY:
                    self.monitoring_ended_at = timezone.now()
                    updated_fields.add("monitoring_ended_at")

            # Pipeline transitions
            # - POTENTIAL -> CANDIDATE when the report is selected for summary generation
            # - READY -> CANDIDATE when new matching signals reopen the report for summary / agentic
            #   research. New signals never reopen RESOLVED: a recurring issue starts a fresh
            #   report, linked to the resolved one via related_to artefacts (see
            #   assign_and_emit_signal_activity).
            case (S.POTENTIAL | S.READY, S.CANDIDATE):
                self.promoted_at = timezone.now()
                updated_fields.add("promoted_at")

            case (S.CANDIDATE, S.IN_PROGRESS):
                if signals_at_run_increment is None:
                    raise ValueError("signals_at_run_increment is required for candidate -> in_progress")
                self.last_run_at = timezone.now()
                self.signals_at_run = self.signal_count + signals_at_run_increment
                self.run_count += 1
                self.startup_failure = None
                updated_fields.add("startup_failure")
                updated_fields.update(["last_run_at", "signals_at_run", "run_count"])

            # A summary run paused mid-workflow by the self-driving credits quota gate returns to
            # CANDIDATE, so the report re-promotes on the next matching signal instead of sticking
            # in IN_PROGRESS (which no promotion rule ever picks up). No side effects: promoted_at
            # is still accurate, and run_count / signals_at_run keep the values the aborted run
            # advanced them to (run_count feeds Temporal workflow IDs and must never roll back).
            case (S.IN_PROGRESS, S.CANDIDATE):
                pass

            case (S.IN_PROGRESS, S.READY):
                if title is None or summary is None:
                    raise ValueError("title and summary are required for in_progress -> ready")
                self.title = title
                self.summary = summary
                self.error = None
                self.startup_failure = None
                updated_fields.update(["title", "summary", "error", "startup_failure"])

            # A `None` title or summary keeps the current one, so a run that did no research (e.g. no
            # repository selected) does not erase the content the report is searched and deduplicated by.
            case (S.IN_PROGRESS, S.PENDING_INPUT):
                if error is None:
                    raise ValueError("error is required for in_progress -> pending_input")
                if title is not None:
                    self.title = title
                    updated_fields.add("title")
                if summary is not None:
                    self.summary = summary
                    updated_fields.add("summary")
                self.error = error
                updated_fields.add("error")

            # Reset to potential (from in_progress via actionability judge, from suppressed, or by user snooze)
            case (
                S.IN_PROGRESS
                | S.PENDING_INPUT
                | S.SUPPRESSED
                | S.READY
                | S.MONITORING
                | S.RESOLVED
                | S.CLOSED
                | S.FAILED,
                S.POTENTIAL,
            ):
                self.promoted_at = None
                updated_fields.add("promoted_at")
                if self.status == S.SUPPRESSED:
                    self.status_before_suppression = None
                    updated_fields.add("status_before_suppression")
                if snooze_for is not None:
                    self.signals_at_run = self.signal_count + snooze_for
                    updated_fields.add("signals_at_run")
                if reset_weight:
                    self.total_weight = 0.0
                    updated_fields.add("total_weight")
                if error is not None:
                    self.error = error
                    updated_fields.add("error")

            # Restore (un-archive) a suppressed report to the researched, user-visible state it held
            # before suppression. Title/summary/error are already set from the earlier research run,
            # so they are preserved as-is. In-flight states (candidate/in_progress) are never restored
            # here — they have no live workflow to resume and instead route back through POTENTIAL above.
            case (S.SUPPRESSED, S.PENDING_INPUT | S.READY | S.RESOLVED | S.CLOSED | S.FAILED):
                if self.status_before_suppression == S.MONITORING and new_status in (S.RESOLVED, S.CLOSED):
                    self.monitoring_ended_at = timezone.now()
                    updated_fields.add("monitoring_ended_at")
                self.status_before_suppression = None
                updated_fields.add("status_before_suppression")

            # Any non-deleted status can fail
            case (S.POTENTIAL | S.CANDIDATE | S.IN_PROGRESS | S.PENDING_INPUT | S.READY | S.RESOLVED, S.FAILED):
                if error is None:
                    raise ValueError("error is required for transition to failed")
                self.error = error
                updated_fields.add("error")

            # Any non-deleted status can be suppressed
            case (
                S.POTENTIAL
                | S.CANDIDATE
                | S.IN_PROGRESS
                | S.PENDING_INPUT
                | S.READY
                | S.MONITORING
                | S.RESOLVED
                | S.CLOSED
                | S.FAILED,
                S.SUPPRESSED,
            ):
                # Remember where it was so "restore" can return it there (see restore_target_status).
                self.status_before_suppression = current_status
                self.promoted_at = None
                updated_fields.update(["status_before_suppression", "promoted_at"])

            # Any non-deleted status can be deleted
            case (
                S.POTENTIAL
                | S.CANDIDATE
                | S.IN_PROGRESS
                | S.PENDING_INPUT
                | S.READY
                | S.MONITORING
                | S.RESOLVED
                | S.CLOSED
                | S.FAILED
                | S.SUPPRESSED,
                S.DELETED,
            ):
                pass

            case (S.RESOLVED | S.CLOSED, S.READY):
                pass

            # A person's actionability moves a researched report between the two statuses the
            # pipeline routes a judgment to (see `update_report_actionability`).
            case (S.READY, S.PENDING_INPUT):
                if error is None:
                    raise ValueError("error is required for ready -> pending_input")
                self.error = error
                updated_fields.add("error")

            case (S.PENDING_INPUT, S.READY):
                self.error = None
                updated_fields.add("error")

            # Only researched reports can resolve
            # Reports are marked resolved when the linked implementation PR is merged (see tasks GitHub webhook)
            # FAILED resolves too: a run that died in processing still describes real work, and
            # whoever fixed it needs a way to say so. Without this edge the only exit is a
            # dismissal, which used to make the report a sink for every later recurrence.
            case (S.PENDING_INPUT | S.READY | S.FAILED | S.CLOSED, S.RESOLVED):
                # Just pass through to status setting
                pass

            case _:
                raise InvalidStatusTransition(self.status, new_status)

        # First arrival into a user-visible status (the inbox lists READY, PENDING_INPUT, and FAILED).
        # Set-once: re-research and suppress/restore cycles keep the original timestamp, so a
        # report only ever counts once toward SignalTeamConfig.max_reports_per_day.
        if new_status in (S.READY, S.PENDING_INPUT, S.FAILED) and self.first_visible_at is None:
            self.first_visible_at = timezone.now()
            updated_fields.add("first_visible_at")

        self.status = new_status
        if new_status in (S.POTENTIAL, S.READY) and self.monitoring_started_at is not None:
            self.monitoring_started_at = None
            self.monitoring_ended_at = None
            updated_fields.update(["monitoring_started_at", "monitoring_ended_at"])
        updated_fields.update(["status", "updated_at"])
        return list(updated_fields)

    @classmethod
    def refresh_latest_actionability(cls, *, team_id: int, report_id: Any) -> bool:
        """Recompute the cached actionability from the artefact log and store it on the row.

        Returns whether the row changed, and False when the report no longer exists. The row is
        locked for the read and the write, so two judgment writers cannot interleave: without the
        lock, a writer that read the log before a concurrent judgment committed would overwrite
        the cache with the older value once the other writer released the row.
        """
        with transaction.atomic():
            # FOR NO KEY UPDATE, not FOR UPDATE: an artefact insert holds KEY SHARE on its report
            # through the foreign key, and FOR UPDATE conflicts with that, so two concurrent
            # judgment writers would deadlock.
            row = (
                cls.objects.select_for_update(no_key=True)
                .filter(team_id=team_id, id=report_id)
                .values_list("latest_actionability", "latest_already_addressed")
                .first()
            )
            if row is None:
                return False
            latest = SignalReportArtefact.latest_actionability(report_id)
            if row == (latest.actionability, latest.already_addressed):
                return False
            # `update()`, not `save()`: refreshing a cache must not bump `updated_at`, which the
            # inbox sorts on, or fire the report's own save receivers.
            cls.objects.filter(id=report_id).update(
                latest_actionability=latest.actionability, latest_already_addressed=latest.already_addressed
            )
            return True

    def restore_target_status(self) -> "SignalReport.Status":
        """
        The status a suppressed report should return to on restore (un-archive).

        A report archived while fully researched (ready / pending_input / resolved / failed) returns
        to that exact state so it reappears where the user archived it from. Anything else — including
        in-flight states with no live workflow, or legacy rows with no recorded prior status — routes
        back through POTENTIAL to re-enter the pipeline.
        """
        S = self.Status
        researched = {S.READY, S.PENDING_INPUT, S.RESOLVED, S.CLOSED, S.FAILED}
        prior = self.status_before_suppression
        if prior == S.MONITORING:
            return S.MONITORING if self._monitoring_enabled() else S.RESOLVED
        if prior in {s.value for s in researched}:
            return S(prior)
        return S.POTENTIAL

    def update_authored_content(self, *, title: str | None = None, summary: str | None = None) -> list[str]:
        """Rewrite an agent-authored report's `title`/`summary` in place, independent of status.

        The pipeline only ever sets title/summary as a side effect of the `IN_PROGRESS -> READY`
        (or `-> PENDING_INPUT`) transition — there is no path to edit them on an already-surfaced
        report. The scout report-authoring channel needs one: `emit_report` writes them at creation
        (a report born READY, not transitioned there) and `edit_report` rewrites them afterwards.

        Only the provided fields change; passing neither is a no-op. Returns the modified field names
        (with `updated_at`) for a targeted `save(update_fields=...)`; does NOT call `.save()` — the
        caller owns the write so it can batch this with other changes in one transaction.
        """
        updated_fields: set[str] = set()
        # Compared before assigning, so an idempotent re-send of the current text is a no-op. The REST
        # PATCH path already compares this way, and a spurious "changed" here would cost a needless
        # save, a misleading edit-history note, and a retracted embedding (see receivers.py).
        if title is not None and title != self.title:
            self.title = title
            updated_fields.add("title")
        if summary is not None and summary != self.summary:
            self.summary = summary
            updated_fields.add("summary")
        if updated_fields:
            updated_fields.add("updated_at")
        return list(updated_fields)

    @staticmethod
    def _merge_task_runs(
        artefact_rows: "list[tuple[datetime, str]]",
        report_task_rows: "list[tuple[datetime, str | None, Any]]",
        *,
        product: str | None,
        type: str | None,
    ) -> list[TaskRunArtefact]:
        """Merge `task_run` artefact contents with faked-from-`SignalReportTask` runs into one
        de-duplicated, oldest-first list — the view that would exist once the backfill has run.

        A `SignalReportTask` row is surfaced as the `task_run` artefact the backfill would create
        for it (same `(product, type)` mapping). De-dup is by `task_id` (mirroring the backfill,
        which skips a task that already has an artefact); when a task appears in both sources the
        real artefact wins, since on equal timestamps it is ordered first.
        """
        # (created_at, source_rank, run); source_rank 0 = real artefact, so it wins ties.
        candidates: list[tuple[datetime, int, TaskRunArtefact]] = []
        for created_at, content in artefact_rows:
            try:
                run = TaskRunArtefact.model_validate_json(content)
            except ValidationError:
                continue  # tolerate malformed legacy TextField content
            candidates.append((created_at, 0, run))
        for created_at, relationship, task_id in report_task_rows:
            run_product, run_type = task_run_identifier_for_legacy_relationship(relationship)
            candidates.append(
                (created_at, 1, TaskRunArtefact(task_id=str(task_id), run_id=None, product=run_product, type=run_type))
            )

        candidates = [
            c
            for c in candidates
            if (product is None or c[2].product == product) and (type is None or c[2].type == type)
        ]
        candidates.sort(key=lambda c: (c[0], c[1]))

        seen: set[str] = set()
        result: list[TaskRunArtefact] = []
        for _created_at, _rank, run in candidates:
            if run.task_id in seen:
                continue
            seen.add(run.task_id)
            result.append(run)
        return result

    @classmethod
    def associated_task_runs(
        cls, *, report_id: str, team_id: int | None = None, product: str | None = None, type: str | None = None
    ) -> list[TaskRunArtefact]:
        """The task runs associated with a report, unified across the `task_run` artefact log and the
        legacy `SignalReportTask` gate rows and de-duplicated by task — the view you would get once
        `backfill_task_run_artefacts` has converted every gate row into a `task_run` artefact.

        Gate rows are surfaced as if they were `task_run` artefacts, so "does this report have an
        associated task (of a given product/type)?" is a single question against one artefact-shaped
        list — callers should not query `SignalReportArtefact` / `SignalReportTask` directly. Pass
        `product` / `type` to narrow (e.g. `product="signals", type="implementation"`).
        """
        artefacts = SignalReportArtefact.objects.filter(
            report_id=report_id, type=SignalReportArtefact.ArtefactType.TASK_RUN
        )
        report_tasks = SignalReportTask.objects.filter(report_id=report_id)
        if team_id is not None:
            artefacts = artefacts.filter(team_id=team_id)
            report_tasks = report_tasks.filter(team_id=team_id)
        return cls._merge_task_runs(
            list(artefacts.values_list("created_at", "content")),
            list(report_tasks.values_list("created_at", "relationship", "task_id")),
            product=product,
            type=type,
        )

    @classmethod
    async def aassociated_task_runs(
        cls, *, report_id: str, team_id: int | None = None, product: str | None = None, type: str | None = None
    ) -> list[TaskRunArtefact]:
        """Async counterpart of `associated_task_runs`."""
        artefacts = SignalReportArtefact.objects.filter(
            report_id=report_id, type=SignalReportArtefact.ArtefactType.TASK_RUN
        )
        report_tasks = SignalReportTask.objects.filter(report_id=report_id)
        if team_id is not None:
            artefacts = artefacts.filter(team_id=team_id)
            report_tasks = report_tasks.filter(team_id=team_id)
        return cls._merge_task_runs(
            [row async for row in artefacts.values_list("created_at", "content")],
            [row async for row in report_tasks.values_list("created_at", "relationship", "task_id")],
            product=product,
            type=type,
        )

    @classmethod
    def associated_task_runs_for_reports(
        cls,
        *,
        report_ids: list[str],
        team_id: int | None = None,
        product: str | None = None,
        type: str | None = None,
    ) -> dict[str, list[TaskRunArtefact]]:
        """`associated_task_runs` batched over many reports — two queries total (one for the
        `task_run` artefacts, one for the legacy `SignalReportTask` gate rows) grouped by report in
        memory, rather than the 2N a per-report loop issues. Use this when resolving associations for
        a page of reports (e.g. the inbox list); per-report `associated_task_runs` is the N+1 trap.

        Returns `{report_id: runs}` with each report's runs identical to what `associated_task_runs`
        would return (oldest-first, de-duplicated by task). Reports with no associated runs are
        omitted, so callers can treat a missing key as "no runs".
        """
        if not report_ids:
            return {}

        artefacts = SignalReportArtefact.objects.filter(
            report_id__in=report_ids, type=SignalReportArtefact.ArtefactType.TASK_RUN
        )
        report_tasks = SignalReportTask.objects.filter(report_id__in=report_ids)
        if team_id is not None:
            artefacts = artefacts.filter(team_id=team_id)
            report_tasks = report_tasks.filter(team_id=team_id)

        artefact_rows_by_report: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
        for report_id, created_at, content in artefacts.values_list("report_id", "created_at", "content"):
            artefact_rows_by_report[str(report_id)].append((created_at, content))

        task_rows_by_report: dict[str, list[tuple[datetime, str | None, Any]]] = defaultdict(list)
        for report_id, created_at, relationship, task_id in report_tasks.values_list(
            "report_id", "created_at", "relationship", "task_id"
        ):
            task_rows_by_report[str(report_id)].append((created_at, relationship, task_id))

        result: dict[str, list[TaskRunArtefact]] = {}
        for report_id in {str(rid) for rid in report_ids}:
            runs = cls._merge_task_runs(
                artefact_rows_by_report.get(report_id, []),
                task_rows_by_report.get(report_id, []),
                product=product,
                type=type,
            )
            if runs:
                result[report_id] = runs
        return result

    @classmethod
    def synthetic_legacy_task_run_artefacts(
        cls, *, report_id: str, team_id: int, existing_artefacts: "list[SignalReportArtefact]"
    ) -> "list[SignalReportArtefact]":
        """Unsaved `task_run` artefacts standing in for legacy `SignalReportTask` rows whose task is
        not yet represented in the artefact log, so a report's research / implementation /
        repo-selection associations surface in the artefact list even before
        `backfill_task_run_artefacts` has converted its gate rows.

        De-duplicated by task against the `task_run` artefacts already in `existing_artefacts` (a
        real row always wins); each synthetic row borrows its `SignalReportTask` id and `created_at`
        so it is stable across polls and chronologically correct, and applies the same
        `(product, type)` mapping the backfill would. Never saved — the backfill is what persists
        them for real; this is the read-time view of that union (the row-level counterpart of
        `associated_task_runs`).
        """
        seen_task_ids: set[str] = set()
        for artefact in existing_artefacts:
            if artefact.type != SignalReportArtefact.ArtefactType.TASK_RUN:
                continue
            try:
                seen_task_ids.add(TaskRunArtefact.model_validate_json(artefact.content).task_id)
            except ValidationError:
                continue

        synthetic: list[SignalReportArtefact] = []
        report_tasks = SignalReportTask.objects.filter(report_id=report_id, team_id=team_id).order_by("created_at")
        for report_task in report_tasks:
            task_id = str(report_task.task_id)
            if task_id in seen_task_ids:
                continue
            seen_task_ids.add(task_id)
            product, run_type = task_run_identifier_for_legacy_relationship(report_task.relationship)
            synthetic.append(
                SignalReportArtefact(
                    id=report_task.id,
                    team_id=team_id,
                    report_id=report_id,
                    type=SignalReportArtefact.ArtefactType.TASK_RUN,
                    content=TaskRunArtefact(
                        task_id=task_id, run_id=None, product=product, type=run_type
                    ).model_dump_json(),
                    created_at=report_task.created_at,
                    actor_kind=SignalActorKind.TASK,
                    task_id=report_task.task_id,
                )
            )
        return synthetic

    @staticmethod
    def associated_task_runs_filter(report_ref: Any) -> "models.Q":
        """A `Q` matching `tasks.TaskRun`s whose task is associated with the correlated report,
        unified across the `task_run` artefact log and the legacy `SignalReportTask` gate rows —
        the SQL-level counterpart of `associated_task_runs`, for embedding in a queryset
        annotation/filter (e.g. via `tasks` facade subquery helpers) so report→task correlation
        stays in one query instead of N per-report calls.

        `report_ref` is the report-id expression at the nesting depth where the `Q` is embedded —
        inside the facade's `TaskRun` subquery that is one level below the report queryset, so
        `OuterRef(OuterRef("id"))`. Unfiltered by `(product, type)`: those discriminators live in
        the artefact's JSON content, which we deliberately don't cast in SQL — the caller's own run
        filter (e.g. a non-empty `output.pr_url`, which only implementation runs produce) supplies
        the specificity.
        """
        artefact_task_ids = SignalReportArtefact.objects.filter(
            report_id=report_ref, type=SignalReportArtefact.ArtefactType.TASK_RUN, task_id__isnull=False
        ).values("task_id")
        legacy_task_ids = SignalReportTask.objects.filter(report_id=report_ref).values("task_id")
        assignment_task_ids = SignalReportAssignment.all_teams.filter(
            report_id=report_ref,
            actor_kind=SignalActorKind.TASK,
            actor_task_id__isnull=False,
        ).values("actor_task_id")
        return (
            models.Q(task_id__in=artefact_task_ids)
            | models.Q(task_id__in=legacy_task_ids)
            | models.Q(task_id__in=assignment_task_ids)
        )

    @staticmethod
    def reports_for_task_filter(task_id: Any) -> "models.Q":
        """A `Q` on `SignalReport.id` matching the reports `task_id` is associated with, unified
        across the `task_run` artefact log and the legacy `SignalReportTask` gate rows — the
        reverse-direction (task → reports) counterpart of `associated_task_runs_filter`, for
        embedding in a `SignalReport` queryset filter.

        Both subqueries seek the indexed `task_id` FK column (artefact + gate row), so this stays a
        couple of index lookups regardless of how many artefacts a report accumulates.
        """
        artefact_report_ids = SignalReportArtefact.objects.filter(
            type=SignalReportArtefact.ArtefactType.TASK_RUN, task_id=task_id
        ).values("report_id")
        legacy_report_ids = SignalReportTask.objects.filter(task_id=task_id).values("report_id")
        assignment_report_ids = SignalReportAssignment.all_teams.filter(
            actor_kind=SignalActorKind.TASK,
            actor_task_id=task_id,
        ).values("report_id")
        return (
            models.Q(id__in=artefact_report_ids)
            | models.Q(id__in=legacy_report_ids)
            | models.Q(id__in=assignment_report_ids)
        )

    @staticmethod
    def pr_target_report_ids_for_tasks(team_id: int, task_ids: Iterable[Any]) -> set[str]:
        """The reports the tasks' pull requests link to: each task's source report, the reports
        the task attached a pull request to, and its pipeline, legacy and assignment associations.

        A claim alone associates a task with a report, so a triage task that claims many reports
        would link its PR to all of them, and the PR's merge or close would then resolve or
        suppress them all. Claim-only reports are targets only when the task has no other report;
        otherwise the agent attaches the PR to the report it fixes explicitly.
        """
        from products.tasks.backend.facade.api import get_task_signal_report_source_ids  # noqa: PLC0415

        task_ids = {str(task_id) for task_id in task_ids}
        if not task_ids:
            return set()
        direct: dict[str, set[str]] = defaultdict(set)
        claim_only: dict[str, set[str]] = defaultdict(set)

        def add(task_id: Any, report_id: Any, identifier: tuple[str, str] | None) -> None:
            associations = claim_only if identifier == _CLAIM_TASK_RUN_IDENTIFIER else direct
            associations[str(task_id)].add(str(report_id))

        for task_id, report_id, content in SignalReportArtefact.objects.filter(
            team_id=team_id, type=SignalReportArtefact.ArtefactType.TASK_RUN, task_id__in=task_ids
        ).values_list("task_id", "report_id", "content"):
            try:
                run = TaskRunArtefact.model_validate_json(content)
            except ValidationError:
                add(task_id, report_id, None)
                continue
            add(task_id, report_id, (run.product, run.type))
        for task_id, report_id, relationship in SignalReportTask.objects.filter(
            team_id=team_id, task_id__in=task_ids
        ).values_list("task_id", "report_id", "relationship"):
            add(task_id, report_id, task_run_identifier_for_legacy_relationship(relationship))
        for actor_task_id, report_id in SignalReportAssignment.all_teams.filter(
            team_id=team_id, actor_kind=SignalActorKind.TASK, actor_task_id__in=task_ids
        ).values_list("actor_task_id", "report_id"):
            add(actor_task_id, report_id, None)
        for task_id, report_id in SignalReportArtefact.objects.filter(
            team_id=team_id, type=SignalReportArtefact.ArtefactType.PULL_REQUEST, task_id__in=task_ids
        ).values_list("task_id", "report_id"):
            add(task_id, report_id, None)
        for source_task_id, source_id in get_task_signal_report_source_ids(task_ids=task_ids, team_id=team_id).items():
            add(source_task_id, source_id, None)

        targets: set[str] = set()
        for task_id in task_ids:
            associated = direct[task_id] | claim_only[task_id]
            targets |= associated if len(associated) == 1 else direct[task_id]
        return {
            str(report_id)
            for report_id in SignalReport.objects.filter(team_id=team_id, id__in=targets).values_list("id", flat=True)
        }

    @staticmethod
    def reports_for_task_ids_filter(task_ids: Any, *, team_id: int | None = None) -> "models.Q":
        """`reports_for_task_filter` widened to a *set* of tasks: a `Q` on `SignalReport.id` matching
        the reports associated with any task in `task_ids` (a collection or, preferably, a `task_id`
        subquery), unified across the `task_run` artefact log and the legacy `SignalReportTask` gate
        rows.

        Lets a per-report correlated `Exists` over `tasks.TaskRun` be *decorrelated*: drive off the
        small task set (e.g. tasks that produced a PR) and map it to reports here via the indexed
        `task_id` columns, instead of probing the runs once per candidate report.

        Pass `team_id` whenever the caller works within one team. Association rows are always
        same-team as their report, so the scope drops no valid matches, and without it the planner
        can invert the join and scan every team's `task_run` artefacts when `task_ids` is a
        subquery. Only cross-team callers with literal `task_ids` (the PR webhook) leave it unset.
        """
        artefact_rows, legacy_rows, assignment_rows = SignalReport.report_ids_for_task_ids(task_ids, team_id=team_id)
        return models.Q(id__in=artefact_rows) | models.Q(id__in=legacy_rows) | models.Q(id__in=assignment_rows)

    @staticmethod
    def report_ids_for_task_ids(task_ids: Any, *, team_id: int | None = None) -> list["models.QuerySet[Any]"]:
        """The `report_id` querysets behind `reports_for_task_ids_filter`, one per link table. A caller
        can run them as separate indexed lookups instead of one `OR` over `SignalReport`."""
        artefact_rows = SignalReportArtefact.objects.filter(
            type=SignalReportArtefact.ArtefactType.TASK_RUN, task_id__in=task_ids
        )
        legacy_rows = SignalReportTask.objects.filter(task_id__in=task_ids)
        assignment_rows = SignalReportAssignment.all_teams.filter(
            actor_kind=SignalActorKind.TASK,
            actor_task_id__in=task_ids,
        )
        if team_id is not None:
            artefact_rows = artefact_rows.filter(team_id=team_id)
            legacy_rows = legacy_rows.filter(team_id=team_id)
            assignment_rows = assignment_rows.filter(team_id=team_id)
        return [rows.values("report_id") for rows in (artefact_rows, legacy_rows, assignment_rows)]


class SignalReportAssignment(TeamScopedRootMixin, UUIDModel):
    """Read-only legacy ownership and PR links; new work is recorded as artefacts."""

    class PrState(models.TextChoices):
        UNKNOWN = "unknown", "Unknown"
        DRAFT = "draft", "Draft"
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"
        MERGED = "merged", "Merged"

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.OneToOneField(SignalReport, on_delete=models.CASCADE, related_name="assignment")

    actor_kind = models.CharField(max_length=10, choices=SignalActorKind, null=True, blank=True)
    actor_user = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    actor_task_id = models.UUIDField(null=True, blank=True)
    actor_agent = models.CharField(max_length=200, null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    pr_url = models.TextField(null=True, blank=True)
    repository = models.CharField(max_length=200, null=True, blank=True)
    pr_number = models.PositiveBigIntegerField(null=True, blank=True)
    pr_state = models.CharField(max_length=10, choices=PrState, null=True, blank=True)
    pr_merged = models.BooleanField(default=False, db_default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["repository", "pr_number", "team"], name="signals_assign_pr_identity"),
            models.Index(fields=["team", "actor_kind", "actor_user", "actor_agent"], name="signals_assign_actor_idx"),
            models.Index(fields=["team", "actor_kind", "actor_task_id"], name="signals_assign_task_idx"),
        ]

    @property
    def work_state(self) -> SignalReportWorkState:
        if self.report.status in {
            SignalReport.Status.RESOLVED,
            SignalReport.Status.CLOSED,
            SignalReport.Status.MONITORING,
        }:
            return SignalReportWorkState.DONE
        from products.signals.backend.implementation_pr import fetch_implementation_prs_for_reports

        if any(
            pr.state in {self.PrState.UNKNOWN, self.PrState.DRAFT, self.PrState.OPEN}
            for pr in fetch_implementation_prs_for_reports([str(self.report_id)], team_id=self.team_id).get(
                str(self.report_id), []
            )
        ):
            return SignalReportWorkState.IN_REVIEW
        from products.signals.backend.report_claims import get_active_claim

        if get_active_claim(team_id=self.team_id, report_id=self.report_id) is not None:
            return SignalReportWorkState.WORKING
        return SignalReportWorkState.UNCLAIMED


class SignalReportTrackerIssue(TeamScopedRootMixin, UUIDModel):
    """The tracker issue opened for a report's self-driving pull request.

    Teams under a change-management audit cannot merge a pull request unless a tracked work item
    points at it. One row per report records that work item, or records why we could not open one,
    so the team can find the gaps without reading logs.
    """

    class Status(models.TextChoices):
        # Claimed by one auto-start evaluation, which is calling the provider now. Auto-start is
        # re-evaluated from several paths at once, and this row is what keeps two of them from each
        # opening an issue for the same report.
        PENDING = "pending", "Pending"
        CREATED = "created", "Created"
        FAILED = "failed", "Failed"

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.OneToOneField(SignalReport, on_delete=models.CASCADE, related_name="tracker_issue")

    # SET_NULL rather than CASCADE: disconnecting the integration must not erase the audit trail of
    # which issues self-driving already opened.
    integration = models.ForeignKey(
        "posthog.Integration", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The integration kind at creation time, kept so the row still reads correctly once the
    # integration row is gone.
    provider = models.CharField(max_length=50, null=True, blank=True)

    status = models.CharField(max_length=10, choices=Status)
    # Provider identifier, in the same shape the integration clients return: {"id": "ENG-123"} for
    # Linear, {"repository": ..., "number": ...} for GitHub, {"issue_id": ...} for GitLab,
    # {"key": ...} for Jira.
    external_context = models.JSONField(null=True, blank=True)
    issue_url = models.TextField(null=True, blank=True)
    # Short, user-facing reason the issue could not be opened. Set only when status is FAILED.
    failure_reason = models.TextField(null=True, blank=True)
    # When the pull request and the issue were cross-referenced. Null while the run has no PR yet.
    pr_linked_at = models.DateTimeField(null=True, blank=True)
    # When we closed the issue in the provider, after the report was dismissed.
    closed_at = models.DateTimeField(null=True, blank=True)
    close_comment_posted_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        verbose_name = "Signal report tracker issue"
        verbose_name_plural = "Signal report tracker issues"


class SignalReportGithubComment(TeamScopedRootMixin, UUIDModel):
    """A comment self-driving posted on a GitHub issue that raised a report.

    One row per (report, issue). The row is the claim: it is taken before the comment goes out, so a
    re-notified report cannot post a second comment on the same issue, and it records which issues
    already heard back. A claim also blocks the team's other open reports from commenting on that
    issue, so an issue gets one comment at a time.
    """

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="github_comments")

    # "organization/repository", lowercased: GitHub compares it without case, this column does not.
    repository = models.CharField(max_length=200)
    number = models.PositiveBigIntegerField()
    # Null while the claim is held, set once GitHub accepted the comment.
    commented_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(
                fields=["report", "repository", "number"], name="signals_report_github_comment_unique"
            ),
        ]
        verbose_name = "Signal report GitHub comment"
        verbose_name_plural = "Signal report GitHub comments"


class SignalReportSlackThread(UUIDModel):
    """The Slack thread a report notification started, so a reply in it resolves back to the report.

    A notification invites the reader to reply in the thread and mention PostHog, which starts a
    task. Without this row that task has no way back to the report it discusses, so the work never
    reaches the report's own timeline.

    A scout report row also lets a later delivery of the same report update its message in place
    instead of posting the report again.
    """

    class Kind(models.TextChoices):
        INBOX_NOTIFICATION = "inbox_notification", "Inbox notification"
        SCOUT_REPORT = "scout_report", "Scout report"
        SCOUT_REPORT_NOTE = "scout_report_note", "Scout report note"

    objects = EnvironmentScopedManager()
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="slack_threads")
    # SET_NULL rather than CASCADE: a disconnected workspace must not erase the link between a
    # report and the task somebody already started from its thread.
    integration = models.ForeignKey(
        "posthog.Integration", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The resolved Slack channel id, so a config that names the channel differently still matches.
    slack_workspace_id = models.CharField(max_length=64)
    channel = models.CharField(max_length=64)
    # Slack `ts` of the notification message, which is also its thread's root.
    thread_ts = models.CharField(max_length=64)
    # Null on rows written before the kind was recorded. Those rows never match an in-place update.
    kind = models.CharField(max_length=32, choices=Kind, null=True, blank=True)
    # The destination as configured, before Slack resolves it. A member target is a `U…` id here,
    # while `channel` holds the `D…` direct message that Slack opened for it.
    target = models.CharField(max_length=64, null=True, blank=True)
    # Slack `ts` of each threaded reply of a scout report, in summary chunk order.
    reply_ts = models.JSONField(null=True, blank=True)
    notified_pr_urls = ArrayField(models.URLField(max_length=2000), null=True, blank=True)
    # Empty means a project destination; null means the route has no saved recipient scope.
    recipient_user_ids = ArrayField(models.IntegerField(), null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            # One Slack message is one thread, and a thread is about at most one report. Keyed
            # without the team so a second project connected to the same workspace cannot claim a
            # thread another project's report already owns.
            models.UniqueConstraint(
                fields=["slack_workspace_id", "channel", "thread_ts"], name="signals_report_slack_thread_unique"
            ),
        ]
        verbose_name = "Signal report Slack thread"
        verbose_name_plural = "Signal report Slack threads"


class SignalReportPullRequest(TeamScopedRootMixin, UUIDModel):
    State = SignalReportAssignment.PrState

    class ReviewDecision(models.TextChoices):
        APPROVED = "approved", "Approved"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"
        REVIEW_REQUIRED = "review_required", "Review required"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    repository = models.CharField(max_length=200)
    number = models.PositiveBigIntegerField()
    url = models.URLField(max_length=2048)
    state = models.CharField(max_length=10, choices=State, default=State.UNKNOWN)
    review_decision = models.CharField(max_length=20, choices=ReviewDecision, null=True, blank=True)
    merged_at = models.DateTimeField(null=True, blank=True)
    merged_by_login = models.CharField(max_length=255, null=True, blank=True)
    merged_by_github_id = models.BigIntegerField(null=True, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    participant_ids = ArrayField(models.PositiveBigIntegerField(), null=True, blank=True)
    participant_logins = ArrayField(models.CharField(max_length=255), null=True, blank=True)
    participants_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "repository", "number"], name="signals_pr_identity_unique"),
        ]
        indexes = [models.Index(fields=["team", "merged_at"], name="signals_pr_team_merged_idx")]


class SignalEmissionRecord(UUIDModel):
    """Tracks which source records have been emitted as signals.

    Owned by the signals app so source models (e.g. Ticket) stay decoupled.
    One row per source record, upserted on emission.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    source_product = models.CharField(max_length=100)
    source_type = models.CharField(max_length=100)
    source_id = models.CharField(max_length=200)
    emitted_at = models.DateTimeField()
    signal_id = models.CharField(max_length=200, null=True, blank=True)
    report_id = models.CharField(max_length=200, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "source_product", "source_type", "source_id"],
                name="unique_signal_emission_record",
            )
        ]
        indexes = [
            models.Index(
                fields=["team", "source_product", "source_type"],
                name="signals_emission_lookup_idx",
            ),
        ]


class SignalGroupingRecord(TeamScopedRootMixin, UUIDModel):
    """Marks a signal as assigned to a report.

    Grouping retries a failed batch, and the failure can come after the assignment committed.
    The assign step checks this row first, so a retry cannot count the signal on its report again.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    signal_id = models.UUIDField()
    report_id = models.UUIDField()
    # A retry emits the signal document again with this timestamp, so ClickHouse deduplicates it.
    emitted_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "signal_id"], name="signals_grouping_record_unique"),
        ]
        indexes = [
            models.Index(fields=["created_at"], name="signals_grouping_rec_created"),
        ]


def signal_report_artefact_type_choices() -> list[tuple[str, str | Promise]]:
    # Callable so growing the enum doesn't generate a no-op migration.
    return list(SignalReportArtefact.ArtefactType.choices)


_ContentT = TypeVar("_ContentT", bound=BaseModel)


@frozen
class LatestActionability:
    """The `actionability` and `already_addressed` of a report's newest parseable judgment.

    Both `None` when the report has no `actionability_judgment` whose content is a JSON object.
    """

    actionability: str | None
    already_addressed: bool | None

    @classmethod
    def unjudged(cls) -> "LatestActionability":
        return cls(actionability=None, already_addressed=None)


class SignalReportArtefact(UUIDModel):
    class ArtefactType(models.TextChoices):
        VIDEO_SEGMENT = "video_segment"
        SAFETY_JUDGMENT = "safety_judgment"
        ACTIONABILITY_JUDGMENT = "actionability_judgment"
        PRIORITY_JUDGMENT = "priority_judgment"
        SIGNAL_FINDING = "signal_finding"
        REPO_SELECTION = "repo_selection"
        SUGGESTED_REVIEWERS = "suggested_reviewers"
        REVIEWER_CORRECTIONS = "reviewer_corrections"
        PR_OWNER_ASSIGNMENT = "pr_owner_assignment"
        CHANNEL_ASSIGNMENT = "channel_assignment"
        DISMISSAL = "dismissal"
        CODE_REFERENCE = "code_reference"
        COMMIT = "commit"
        TASK_RUN = "task_run"
        NOTE = "note"
        SCOUT_NOTE_LEFT = "scout_note_left"
        TITLE_CHANGE = "title_change"
        SUMMARY_CHANGE = "summary_change"
        CODE_REVIEW = "code_review"
        RELATED_TO = "related_to"
        REPORT_LINK = "report_link"
        SOURCE_ISSUE = "source_issue"
        AUTOSTART_SKIP = "autostart_skip"
        WORK_CLAIM = "work_claim"
        WORK_RELEASE = "work_release"
        PULL_REQUEST = "pull_request"
        CHECK_RESULT = "check_result"
        CHECK_OBSERVATION = "check_observation"
        CHECK_SCHEDULED = "check_scheduled"
        CHECK_AUTHORING = "check_authoring"
        CHECK_EXPIRED = "check_expired"
        CHECK_CANCELLED = "check_cancelled"
        IMPLEMENTATION_DECISION = "implementation_decision"
        IMPLEMENTATION_DISPATCH = "implementation_dispatch"
        IMPLEMENTATION_REPLACEMENT = "implementation_replacement"
        IMPLEMENTATION_HANDOVER = "implementation_handover"
        RANKING_SCORE = "ranking_score"
        IMPACT_MEASUREMENT_PLAN = "impact_measurement_plan"
        SOURCE_SUGGESTION = "source_suggestion"

    # Every artefact is an append-only, point-in-time log entry — nothing is mutated in place by
    # the producers. The two sets below classify *what an entry means*, not how it is written:
    #   - status artefacts describe the report's current state (judgments and repo selection among
    #     them, and the model's current ranking score). They are appended on each change; the
    #     report's *current* status is the latest row of that type by `created_at`. A member does
    #     not have to reach the API: the serializer derives priority/actionability/reviewers with
    #     `order_by("-created_at")[:1]` subqueries, and the rest are read by the pipeline alone.
    #   - log artefacts record discrete work done on a report (code references, commits,
    #     task runs, notes, and title/summary edits). Appended via `add_log`.
    # `signal_finding` is appended too, but its logical identity is `(report, content.signal_id)`:
    # a new signal yields a new entry, re-researching an existing signal appends a new version
    # (latest per signal_id wins). It is intentionally in neither set.
    STATUS_ARTEFACT_TYPES: frozenset[str] = frozenset(
        {
            ArtefactType.SAFETY_JUDGMENT,
            ArtefactType.ACTIONABILITY_JUDGMENT,
            ArtefactType.PRIORITY_JUDGMENT,
            ArtefactType.REPO_SELECTION,
            ArtefactType.SUGGESTED_REVIEWERS,
            ArtefactType.REVIEWER_CORRECTIONS,
            ArtefactType.CHANNEL_ASSIGNMENT,
            ArtefactType.IMPLEMENTATION_DECISION,
            ArtefactType.IMPLEMENTATION_DISPATCH,
            ArtefactType.RANKING_SCORE,
            ArtefactType.SOURCE_SUGGESTION,
            ArtefactType.CHECK_AUTHORING,
        }
    )
    # Rows the scoring sweep writes on every text edit and every new serving manifest. They record
    # no activity a user can see, so the artefact count leaves them out, and the artefact log shows
    # them to staff only.
    SYSTEM_SCORING_ARTEFACT_TYPES: frozenset[str] = frozenset({ArtefactType.RANKING_SCORE})
    INTERNAL_ARTEFACT_TYPES: frozenset[str] = frozenset(
        {ArtefactType.REVIEWER_CORRECTIONS, ArtefactType.PR_OWNER_ASSIGNMENT, ArtefactType.CHECK_AUTHORING}
    )
    # A `report_link` graph is written by hand or by an agent, one report at a time, so a real
    # chain is a handful of reports deep. The budgets guard the cycle walk on the write path
    # against a graph that grew past anything a reader could order. Rows and levels are bounded
    # separately from reports: linking one pair twice is allowed, so a report can hold many rows
    # that name reports the walk already visited, and one level costs one query.
    MAX_REPORT_LINK_GRAPH_NODES = 500
    MAX_REPORT_LINK_GRAPH_ROWS = 5_000
    MAX_REPORT_LINK_GRAPH_LEVELS = 50
    LOG_ARTEFACT_TYPES: frozenset[str] = frozenset(
        {
            ArtefactType.PR_OWNER_ASSIGNMENT,
            ArtefactType.CODE_REFERENCE,
            ArtefactType.COMMIT,
            ArtefactType.TASK_RUN,
            ArtefactType.NOTE,
            ArtefactType.SCOUT_NOTE_LEFT,
            ArtefactType.TITLE_CHANGE,
            ArtefactType.SUMMARY_CHANGE,
            ArtefactType.CODE_REVIEW,
            ArtefactType.RELATED_TO,
            ArtefactType.REPORT_LINK,
            ArtefactType.SOURCE_ISSUE,
            ArtefactType.AUTOSTART_SKIP,
            ArtefactType.IMPLEMENTATION_REPLACEMENT,
            ArtefactType.IMPLEMENTATION_HANDOVER,
            ArtefactType.WORK_CLAIM,
            ArtefactType.WORK_RELEASE,
            ArtefactType.PULL_REQUEST,
            ArtefactType.CHECK_RESULT,
            ArtefactType.CHECK_OBSERVATION,
            ArtefactType.CHECK_SCHEDULED,
            ArtefactType.CHECK_EXPIRED,
            ArtefactType.CHECK_CANCELLED,
            ArtefactType.IMPACT_MEASUREMENT_PLAN,
        }
    )

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="artefacts")
    type = models.CharField(max_length=100, choices=signal_report_artefact_type_choices)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    # Nullable so the migration is a fast, rolling-deploy-safe `ADD COLUMN ... NULL`; `auto_now`
    # populates it on every subsequent save, so existing rows fill in the next time they change.
    updated_at = models.DateTimeField(auto_now=True, null=True)
    # Attribution: who produced this artefact. Exactly one of (created_by, task) is set on new
    # rows — enforced at the write helpers via `ArtefactAttribution`, not as a DB constraint,
    # because legacy rows (and explicit system writes) legitimately carry NULLs in both.
    # SET_NULL: deleting a user/task degrades attribution to "system/unknown" rather than
    # destroying the report's work log.
    actor_kind = models.CharField(max_length=10, choices=SignalActorKind, null=True, blank=True)
    actor_agent = models.CharField(max_length=200, null=True, blank=True)
    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    task = models.ForeignKey("tasks.Task", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Execution permission is bound to this reviewer version independently of writer attribution.
    implementation_authorization = models.JSONField(null=True, blank=True, editable=False)
    claim = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        db_constraint=False,
        db_index=False,
        related_name="work_artefacts",
    )
    pull_request = models.ForeignKey(
        SignalReportPullRequest,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        db_constraint=False,
        db_index=False,
        related_name="report_links",
    )
    channel = models.ForeignKey(
        "tasks.Channel",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        db_constraint=False,
        db_index=False,
        related_name="+",
    )
    # The report a `report_link` row points at, copied out of `content` on every write, so finding
    # the links that point at a report is an index seek instead of a text search of the team's link
    # rows. Null on every other type. A plain id, not a foreign key, because the row is the source
    # report's record of what it said, and `content` keeps naming the target after the target is gone.
    link_target_id = models.UUIDField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["report"], name="signals_sig_report__idx"),
            # For JOINs involving matching a report to artifact of a certain type
            models.Index(fields=["report", "type"], name="signals_sig_report_type_idx"),
            # Latest-wins lookups: artefacts are append-only, so deriving the current status / log
            # tail is `WHERE report=? AND type=? ORDER BY created_at DESC` — this makes it a seek.
            models.Index(fields=["report", "type", "-created_at"], name="signals_sig_rpt_type_ct_idx"),
            # The corrections feed reads team-wide — a team's recent wrong-repo dismissals across
            # all reports (`repo_corrections`) — which no report-anchored index can serve.
            models.Index(fields=["team", "type", "-created_at"], name="signals_sig_team_type_ct_idx"),
            models.Index(fields=["channel"], name="signals_sig_channel_idx"),
            models.Index(fields=["pull_request", "report"], name="signals_artefact_pr_report_idx"),
            models.Index(fields=["claim"], name="signals_artefact_claim_idx"),
            models.Index(
                fields=["id"],
                condition=models.Q(type="implementation_decision"),
                name="signals_dispatch_sweep_idx",
            ),
            models.Index(
                fields=["link_target_id"],
                condition=models.Q(type="report_link"),
                name="signals_link_target_idx",
            ),
        ]

    @classmethod
    def counts_by_report(cls, report_ids: list[str], *, monitoring_enabled: bool = True) -> dict[str, int]:
        """How many artefacts each report has, in one grouped query over the page.

        The inbox list renders this count for every row it returns. A correlated subquery makes
        Postgres count a report's artefacts before the page limit applies, so the whole team's
        reports get counted to render 25. Reports with no artefacts are omitted, and so are
        internal assignment and system scoring rows.
        """
        if not report_ids:
            return {}
        rows = (
            cls.objects.filter(report_id__in=report_ids)
            .exclude(
                type__in=cls.SYSTEM_SCORING_ARTEFACT_TYPES
                | cls.INTERNAL_ARTEFACT_TYPES
                | ({cls.ArtefactType.CHECK_OBSERVATION} if not monitoring_enabled else set())
            )
            .values("report_id")
            .annotate(artefact_count=models.Count("*"))
        )
        return {str(row["report_id"]): row["artefact_count"] for row in rows}

    @classmethod
    def live_channel_ids_by_report(cls, report_ids: list[str]) -> dict[str, uuid.UUID]:
        """The space each report is assigned to, in one query over the page.

        The assignment is the newest `channel_assignment` artefact. A report whose newest
        assignment points at a deleted space counts as unassigned, and is omitted like a report
        that was never assigned.
        """
        if not report_ids:
            return {}
        rows = (
            cls.objects.filter(report_id__in=report_ids, type=cls.ArtefactType.CHANNEL_ASSIGNMENT)
            .order_by("report_id", "-created_at")
            .distinct("report_id")
            .values_list("report_id", "channel_id", "channel__deleted")
        )
        return {str(report_id): channel_id for report_id, channel_id, deleted in rows if deleted is False}

    @classmethod
    def latest_actionability(cls, report_id: Any) -> LatestActionability:
        """The newest parseable `actionability_judgment` of a report, as `SignalReport` caches it.

        Entries that are not JSON objects are skipped rather than ending the search, so one
        malformed row cannot hide the judgment written before it.
        """
        rows = cls.objects.filter(report_id=report_id, type=cls.ArtefactType.ACTIONABILITY_JUDGMENT).order_by(
            "-created_at"
        )
        for content in rows.values_list("content", flat=True).iterator(chunk_size=20):
            try:
                parsed = json.loads(content)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(parsed, dict):
                continue
            actionability = parsed.get("actionability")
            already_addressed = parsed.get("already_addressed")
            return LatestActionability(
                actionability=actionability if isinstance(actionability, str) else None,
                already_addressed=already_addressed if isinstance(already_addressed, bool) else None,
            )
        return LatestActionability.unjudged()

    @classmethod
    def _create(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: ArtefactContent,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
        implementation_authorization: ImplementationAuthorization | None = None,
    ) -> "SignalReportArtefact":
        """Single write funnel: derive the row's type from the content model's class, map
        attribution to columns, and insert. Content is a typed model (parsed at the API boundary
        or constructed directly), so a row's type can never mismatch its content shape and no row
        can be written unattributed.
        """
        # A task_run's content.task_id is the same association as the row's `task` FK — they must
        # not diverge. The FK comes from attribution, so require task attribution that matches.
        if isinstance(content, TaskRunArtefact) and content.task_id != attribution.task_id:
            raise ArtefactContentValidationError("task_run content.task_id must match the artefact's attributed task")
        if attribution.task_id and not claim_id and artefact_type_for(content) in {"commit", "note", "task_run"}:
            from products.signals.backend.report_claims import actor_works_under_claim, get_active_claim

            active = get_active_claim(team_id=team_id, report_id=report_id)
            if (
                active
                and actor_works_under_claim(active, attribution)
                and cls.objects.filter(team_id=team_id, id=active.claim_id).exists()
            ):
                claim_id = str(active.claim_id)
        if (
            claim_id
            and not cls.objects.filter(
                id=claim_id, team_id=team_id, report_id=report_id, type=cls.ArtefactType.WORK_CLAIM
            ).exists()
        ):
            raise ArtefactContentValidationError("Claim must belong to this report and team.")
        return cls.objects.create(
            team_id=team_id,
            report_id=report_id,
            type=artefact_type_for(content),
            content=content.model_dump_json(),
            implementation_authorization=implementation_authorization.model_dump()
            if implementation_authorization
            else None,
            actor_kind=attribution.kind,
            actor_agent=attribution.agent_name,
            created_by_id=attribution.user_id,
            task_id=attribution.task_id,
            claim_id=claim_id,
            channel_id=content.channel_id if isinstance(content, ChannelAssignment) else None,
            link_target_id=content.report_id if isinstance(content, ReportLink) else None,
        )

    @classmethod
    def append_status(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: StatusArtefactContent,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
        reevaluate_autostart: bool = True,
        reviewer_proposal: ReviewerProposal | None = None,
        reviewer_edit: ReviewerEdit | None = None,
        implementation_authorization: ImplementationAuthorization | None = None,
    ) -> "SignalReportArtefact":
        """Append a new version of a status artefact (see `STATUS_ARTEFACT_TYPES`) and return it.

        Status artefacts are append-only: each (re)assessment creates a new row, and the report's
        current status is the latest row of that type (by `created_at`).

        Appending a `suggested_reviewers` status re-evaluates auto-start on commit (idempotent),
        since changing reviewers can newly satisfy it. Callers that orchestrate auto-start
        themselves with full in-hand context — the agentic pipeline / custom agents, which run on
        the async worker and call it directly — pass ``reevaluate_autostart=False``.
        """
        if artefact_type_for(content) not in cls.STATUS_ARTEFACT_TYPES:
            raise ValueError(f"{type(content).__name__} is not a status artefact content model")
        if artefact_type_for(content) == cls.ArtefactType.REVIEWER_CORRECTIONS:
            raise ArtefactContentValidationError("Use reviewer edits to record corrections.")
        if isinstance(content, SuggestedReviewers):
            # The rules import this model; load them only on a reviewer write.
            from posthog.models.team.team import Team

            from products.signals.backend.report_claims import actor_works_under_claim, get_active_claim
            from products.signals.backend.reviewer_rules import ReviewerRules, contains_reviewer

            rules = ReviewerRules(team=Team.objects.get(id=team_id), report_id=report_id)
            with transaction.atomic():
                SignalReport.objects.select_for_update().exclude(status=SignalReport.Status.DELETED).get(
                    team_id=team_id, id=report_id
                )
                if claim_id:
                    claim = get_active_claim(team_id=team_id, report_id=report_id)
                    if (
                        claim is None
                        or str(claim.claim_id) != claim_id
                        or not actor_works_under_claim(claim, attribution)
                    ):
                        raise ArtefactContentValidationError("Claim is stale or belongs to another actor.")
                update = rules.prepare(content, attribution=attribution, proposal=reviewer_proposal, edit=reviewer_edit)
                if update.corrections is not None:
                    cls._create(
                        team_id=team_id,
                        report_id=report_id,
                        content=update.corrections,
                        attribution=attribution,
                        claim_id=claim_id,
                    )
                current_reviewers = cls._parse_as(update.current, SuggestedReviewers)
                unchanged = current_reviewers == update.reviewers
                retains_reviewers = (
                    implementation_authorization is not None
                    and implementation_authorization.mode == "reviewer"
                    and (
                        current_reviewers is None
                        or any(
                            contains_reviewer(tuple(current_reviewers.root), entry) for entry in update.reviewers.root
                        )
                    )
                )
                if update.current is not None and reviewer_edit is None and (unchanged or retains_reviewers):
                    implementation_authorization = ImplementationAuthorization.from_stored(
                        update.current.implementation_authorization
                    )
                authorization = implementation_authorization.model_dump() if implementation_authorization else None
                if (
                    update.current is not None
                    and unchanged
                    and update.current.implementation_authorization == authorization
                ):
                    return update.current
                artefact = cls._create(
                    team_id=team_id,
                    report_id=report_id,
                    content=update.reviewers,
                    implementation_authorization=implementation_authorization,
                    attribution=attribution,
                    claim_id=claim_id,
                )
                if reevaluate_autostart and (not update.protected or rules.effects_enabled):
                    cls._schedule_autostart_reevaluation(
                        team_id=team_id,
                        report_id=str(report_id),
                        triggering_user_id=implementation_authorization.user_id
                        if implementation_authorization
                        else None,
                    )
                return artefact
        return cls._create(
            team_id=team_id, report_id=report_id, content=content, attribution=attribution, claim_id=claim_id
        )

    @classmethod
    def _latest_of(
        cls,
        *,
        team_id: int,
        report_id: str,
        model: builtins.type[BaseModel],
        created_before: datetime | None,
        created_after: datetime | None,
    ) -> "models.QuerySet[SignalReportArtefact]":
        artefacts = cls.objects.filter(team_id=team_id, report_id=report_id, type=artefact_type_for_model(model))
        if created_before is not None:
            artefacts = artefacts.filter(created_at__lte=created_before)
        if created_after is not None:
            artefacts = artefacts.filter(created_at__gte=created_after)
        # `id` breaks a `created_at` tie, so two readers never disagree on which row is the latest.
        return artefacts.order_by("-created_at", "-id").only("content")

    @staticmethod
    def _parse_as(artefact: "SignalReportArtefact | None", model: builtins.type[_ContentT]) -> _ContentT | None:
        if artefact is None:
            return None
        try:
            return model.model_validate_json(artefact.content)
        except ValidationError:
            return None

    @classmethod
    def latest_content(
        cls,
        *,
        team_id: int,
        report_id: str,
        model: builtins.type[_ContentT],
        created_before: datetime | None = None,
        created_after: datetime | None = None,
    ) -> _ContentT | None:
        """The newest artefact of `model`'s type on the report, parsed, or None when there is none or
        it doesn't parse. The read side of `append_status`: a status type's current value is its
        newest row. `created_before` / `created_after` bound the rows considered, inclusively."""
        artefact = cls._latest_of(
            team_id=team_id,
            report_id=report_id,
            model=model,
            created_before=created_before,
            created_after=created_after,
        ).first()
        return cls._parse_as(artefact, model)

    @classmethod
    async def alatest_content(
        cls,
        *,
        team_id: int,
        report_id: str,
        model: builtins.type[_ContentT],
        created_before: datetime | None = None,
        created_after: datetime | None = None,
    ) -> _ContentT | None:
        """Async `latest_content`."""
        artefact = await cls._latest_of(
            team_id=team_id,
            report_id=report_id,
            model=model,
            created_before=created_before,
            created_after=created_after,
        ).afirst()
        return cls._parse_as(artefact, model)

    @classmethod
    def latest_person_content(
        cls, *, team_id: int, report_id: str, model: builtins.type[_ContentT]
    ) -> _ContentT | None:
        """The newest artefact of `model`'s type, parsed, when a person wrote it, else None.

        A person is any write with a user principal (`created_by`), from the app or from their own
        agent. A pipeline, scout, or system write leaves `created_by` null. Agent stages read this to
        keep a decision a person made instead of writing their own over it.
        """
        artefact = (
            cls._latest_of(team_id=team_id, report_id=report_id, model=model, created_before=None, created_after=None)
            .only("content", "created_by_id")
            .first()
        )
        if artefact is None or artefact.created_by_id is None:
            return None
        return cls._parse_as(artefact, model)

    @classmethod
    def append_finding(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: SignalFinding,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
    ) -> "SignalReportArtefact":
        """Append a `signal_finding` artefact (one investigation result; latest per `signal_id` wins).

        `signal_finding` is neither a status nor a log type — it has its own identity keyed by the
        finding's `signal_id` — so it gets a dedicated appender rather than going through
        `append_status` / `add_log`.
        """
        return cls._create(
            team_id=team_id, report_id=report_id, content=content, attribution=attribution, claim_id=claim_id
        )

    @classmethod
    def append_dismissal(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: Dismissal,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
    ) -> "SignalReportArtefact":
        """Append a `dismissal` artefact (dismissal/snooze feedback; entries stack over time).

        `dismissal` is neither a status nor a log type — each dismissal is its own point-in-time
        record — so it gets a dedicated appender.
        """
        return cls._create(
            team_id=team_id, report_id=report_id, content=content, attribution=attribution, claim_id=claim_id
        )

    @staticmethod
    def _schedule_autostart_reevaluation(
        *, team_id: int, report_id: str, triggering_user_id: int | None = None
    ) -> None:
        """After the current transaction commits, re-evaluate auto-start for the report.

        Changing a report's suggested reviewers can newly satisfy auto-start (e.g. adding a
        reviewer whose autonomy threshold qualifies), so any path that appends a reviewers status
        re-runs the idempotent auto-start check. Scheduled on commit so the new reviewers are
        visible and the task-start side effect isn't rolled back; best-effort so it never breaks
        the write. Imported lazily to avoid a models <-> auto_start import cycle.
        """

        def _run() -> None:
            from products.signals.backend import auto_start

            try:
                async_to_sync(auto_start.maybe_autostart_from_report_artefacts)(
                    team_id=team_id, report_id=report_id, triggering_user_id=triggering_user_id
                )
            except Exception:
                logger.exception(
                    "signals reviewer-change auto-start re-evaluation failed", extra={"report_id": report_id}
                )

        transaction.on_commit(_run)

    @classmethod
    def _report_link_reaches(cls, *, team_id: int, kind: ReportLinkKind, start: str, goal: str) -> bool:
        """Whether `goal` is reachable from `start` by following `report_link` rows of one kind.

        Breadth-first, one query per level rather than one per report, because the depth of a real
        chain is small and the fan-out is not. Exhausting any budget answers True: the graph is
        then too large to order, which is the same outcome for the caller as a cycle, and the walk
        runs while the team's link lock is held so it must not become the slow step.
        """
        seen = {start}
        frontier = [start]
        rows_read = 0
        levels = 0
        while frontier:
            levels += 1
            if levels > cls.MAX_REPORT_LINK_GRAPH_LEVELS:
                return True
            stored = cls.objects.filter(
                team_id=team_id, report_id__in=frontier, type=cls.ArtefactType.REPORT_LINK
            ).values_list("content", flat=True)[: cls.MAX_REPORT_LINK_GRAPH_ROWS - rows_read + 1]
            next_frontier: list[str] = []
            for raw in stored:
                rows_read += 1
                if rows_read > cls.MAX_REPORT_LINK_GRAPH_ROWS:
                    return True
                try:
                    link = ReportLink.model_validate_json(raw)
                except ValidationError:
                    # A row that no longer parses names no edge. Reads of the artefact log are
                    # tolerant of legacy content everywhere else too.
                    continue
                if link.kind != kind:
                    continue
                if link.report_id == goal:
                    return True
                if link.report_id in seen:
                    continue
                seen.add(link.report_id)
                next_frontier.append(link.report_id)
            if len(seen) > cls.MAX_REPORT_LINK_GRAPH_NODES:
                return True
            frontier = next_frontier
        return False

    @classmethod
    def validate_report_link(cls, *, team_id: int, report_id: str, content: ReportLink) -> None:
        """Check a `report_link` before it is written, raising `ArtefactContentValidationError`.

        Three invariants, in ascending cost. A report cannot link to itself. A report can only
        link to a live report in the same team, which keeps the link inside one tenant and stops
        a typo'd id from parking a dangling edge in the log. A link must not close a cycle among
        links of its own kind, so a reader can always order the graph (a dependency chain has a
        first report). Kinds are checked independently: "A depends_on B" and "A duplicate_of B"
        are separate claims, and only a loop within one kind is a contradiction.
        """
        # `content.report_id` is canonicalized by the schema, so the report it is compared against
        # is canonicalized too. A caller that addressed the report with an uppercase or braced UUID
        # would otherwise slip a self-link past this.
        try:
            source_id = str(uuid.UUID(str(report_id)))
        except ValueError:
            raise ArtefactContentValidationError(f"Report id {report_id!r} is not a UUID.")
        if content.report_id == source_id:
            raise ArtefactContentValidationError("A report cannot link to itself.")
        target_is_live = (
            SignalReport.objects.filter(team_id=team_id, id=content.report_id)
            .exclude(status=SignalReport.Status.DELETED)
            .exists()
        )
        if not target_is_live:
            raise ArtefactContentValidationError(f"Report {content.report_id} was not found in this project.")
        if cls._report_link_reaches(team_id=team_id, kind=content.kind, start=content.report_id, goal=source_id):
            raise ArtefactContentValidationError(
                f"A '{content.kind.value}' link to report {content.report_id} would close a cycle."
            )

    @classmethod
    @contextmanager
    def validated_report_link_write(cls, *, team_id: int, report_id: str, content: ReportLink) -> Iterator[None]:
        """Hold the team's link lock across the check and the write the caller performs in the body.

        The cycle check reads the links of reports the write does not touch, so a row lock cannot
        cover it: two concurrent calls writing A -> B and B -> A land on different reports, both
        pass an unlocked check, and leave a cycle behind. Links are rare and the critical section
        is small, so serializing a team's link writes costs nothing that matters. The lock is
        transaction-scoped, so a caller that already opened a transaction (the scout edit path)
        holds it until its own commit.

        The source report row is locked first, before the advisory lock. The generic artefact
        endpoint already holds `select_for_update` on that row by the time it reaches this guard,
        so taking the two in the opposite order here would let one request hold the row and wait
        for the advisory lock while another holds the advisory lock and waits for the `KEY SHARE`
        lock that inserting the artefact needs. Postgres resolves that cycle by aborting one of
        them, which reaches the caller as a 500.
        """
        try:
            source_id = str(uuid.UUID(str(report_id)))
        except ValueError:
            raise ArtefactContentValidationError(f"Report id {report_id!r} is not a UUID.")
        with transaction.atomic():
            locked = (
                SignalReport.objects.select_for_update()
                .filter(team_id=team_id, id=source_id)
                .values_list("id", flat=True)
                .first()
            )
            if locked is None:
                raise ArtefactContentValidationError(f"Report {source_id} was not found in this project.")
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"signals-report-link:{team_id}"])
            cls.validate_report_link(team_id=team_id, report_id=source_id, content=content)
            yield

    @classmethod
    def add_log(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: LogArtefactContent,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
        write_path: ReportLinkWritePath | None = None,
    ) -> "SignalReportArtefact":
        """Append a log artefact (see `LOG_ARTEFACT_TYPES`) to a report and return it.

        Log artefacts accumulate — each call creates a new row.

        `related_to` links are symmetric: writing A→B here also records B→A on the other report, so
        the link is maintained on the common write path and stays discoverable from either side. The
        reverse row goes through `_create` (not `add_log`) so it doesn't recurse.

        `report_link` is the typed, directed counterpart and gets no mirror row, because the
        direction is what it records. Its invariants are checked here, on the common write path,
        so every surface (the REST API, the MCP tools, a scout edit, the pipeline) gets them.
        `write_path` names that surface on the `signals_report_linked` event.
        """
        if artefact_type_for(content) not in cls.LOG_ARTEFACT_TYPES:
            raise ValueError(f"{type(content).__name__} is not a log artefact content model")
        if isinstance(content, ReportLink):
            with cls.validated_report_link_write(team_id=team_id, report_id=str(report_id), content=content):
                artefact = cls._create(
                    team_id=team_id,
                    report_id=report_id,
                    content=content,
                    attribution=attribution,
                    claim_id=claim_id,
                )
            cls._capture_report_linked(artefact, content, write_path)
            cls._schedule_plan_rollup(artefact, content)
            return artefact
        artefact = cls._create(
            team_id=team_id, report_id=report_id, content=content, attribution=attribution, claim_id=claim_id
        )
        if isinstance(content, RelatedTo):
            # Same team_id: reports link only within a team (grouping is per-team), so the reverse
            # row belongs to the same tenant.
            cls._create(
                team_id=team_id,
                report_id=content.report_id,
                content=RelatedTo(report_id=str(report_id)),
                attribution=attribution,
            )
        return artefact

    @staticmethod
    def _capture_report_linked(
        artefact: "SignalReportArtefact", content: ReportLink, write_path: ReportLinkWritePath | None
    ) -> None:
        """Count the link after it commits, from the one write path every producer shares.

        Scheduled on commit so a rolled-back write is never counted, and imported lazily to avoid a
        models <-> typed_report_links import cycle.
        """

        def _run() -> None:
            from products.signals.backend.typed_report_links import ReportEdge, capture_report_linked

            capture_report_linked(
                team_id=artefact.team_id,
                edge=ReportEdge(
                    source_id=str(artefact.report_id),
                    kind=content.kind,
                    target_id=content.report_id,
                    reason=content.reason,
                ),
                actor_kind=artefact.actor_kind,
                actor_agent=artefact.actor_agent,
                write_path=write_path,
            )

        transaction.on_commit(_run)

    @staticmethod
    def _schedule_plan_rollup(artefact: "SignalReportArtefact", content: ReportLink) -> None:
        """Close the plan when a step joins it after the step itself closed.

        The roll-up otherwise runs from the step's status change, and a `part_of` row written on a
        report that is already resolved or archived announces no change. Only a closed source is
        worth the walk, because an open step leaves its plan open anyway. Scheduled on commit so
        the new row is visible, best-effort so it never breaks the write, and imported lazily to
        avoid a models <-> plan_rollup import cycle.
        """
        if content.kind != ReportLinkKind.PART_OF:
            return

        def _run() -> None:
            from products.signals.backend.plan_rollup import roll_up_plan_parents

            try:
                report = (
                    SignalReport.objects.using("default")
                    .filter(team_id=artefact.team_id, id=artefact.report_id)
                    .only("status", "team_id")
                    .first()
                )
                if report is None or report.effective_status not in (
                    SignalReport.Status.RESOLVED,
                    SignalReport.Status.SUPPRESSED,
                ):
                    return
                roll_up_plan_parents(team_id=artefact.team_id, report_id=str(artefact.report_id))
            except Exception:
                logger.exception(
                    "signals.plan_rollup.after_link_write_failed",
                    extra={"report_id": str(artefact.report_id)},
                )

        transaction.on_commit(_run)

    @classmethod
    def append(
        cls,
        *,
        team_id: int,
        report_id: str,
        content: ArtefactContent,
        attribution: ArtefactAttribution,
        claim_id: str | None = None,
        reevaluate_autostart: bool = True,
        reviewer_proposal: ReviewerProposal | None = None,
        reviewer_edit: ReviewerEdit | None = None,
        implementation_authorization: ImplementationAuthorization | None = None,
    ) -> "SignalReportArtefact":
        """Append an artefact of any content model, routing to its type's append semantics.

        Status types are latest-wins (`append_status`), `signal_finding` is keyed by signal_id,
        `dismissal` entries stack, log types accumulate (`add_log`), and anything else
        (`video_segment`) is a plain append. This model-level helper accepts every content model —
        an agent can append a new status version just like the pipeline, and the newest row of a
        status type is the report's canonical status. (The HTTP write API additionally refuses
        legacy read-only types such as `video_segment` — see `NON_WRITABLE_ARTEFACT_TYPES`.)

        Log types route through `add_log` (not straight to `_create`) so its side effects — e.g. the
        symmetric `related_to` back-link — are maintained no matter which write path is used.
        """
        artefact_type = artefact_type_for(content)
        if artefact_type in cls.STATUS_ARTEFACT_TYPES:
            return cls.append_status(
                team_id=team_id,
                report_id=report_id,
                content=cast(StatusArtefactContent, content),
                attribution=attribution,
                reevaluate_autostart=reevaluate_autostart,
                reviewer_proposal=reviewer_proposal,
                reviewer_edit=reviewer_edit,
                implementation_authorization=implementation_authorization,
                claim_id=claim_id,
            )
        if artefact_type in cls.LOG_ARTEFACT_TYPES:
            return cls.add_log(
                team_id=team_id,
                report_id=report_id,
                content=cast(LogArtefactContent, content),
                attribution=attribution,
                claim_id=claim_id,
            )
        return cls._create(
            team_id=team_id, report_id=report_id, content=content, attribution=attribution, claim_id=claim_id
        )

    def update_content(self, content: str | dict | list) -> None:
        """Replace this artefact's content in place (bumps `updated_at`), parsed and validated
        against the row's type. Attribution is creation-time only — edits don't reassign it.

        Editing the latest `suggested_reviewers` row changes the report's canonical reviewers,
        so it re-evaluates auto-start the same way appending a new reviewers row does."""
        if self.type == self.ArtefactType.IMPACT_MEASUREMENT_PLAN:
            raise ArtefactContentValidationError("Append a new measurement version instead of editing one.")
        if self.type in {self.ArtefactType.REVIEWER_CORRECTIONS, self.ArtefactType.SUGGESTED_REVIEWERS}:
            raise ArtefactContentValidationError("Append a reviewer change instead of editing history.")
        parsed = parse_artefact_content(self.type, content)
        # The `task` FK is the association and is creation-time only; an edit must not let
        # content.task_id drift away from it.
        if isinstance(parsed, TaskRunArtefact):
            if str(parsed.task_id) != str(self.task_id):
                raise ArtefactContentValidationError(
                    "task_run content.task_id must match the artefact's task and cannot be reassigned by editing"
                )
            # (product, type) is the run's purpose and feeds the per-report task cap, which counts
            # non-pipeline signals runs; letting an edit relabel a discussion as pipeline work
            # would free its slot in the count.
            existing = parse_artefact_content(self.type, self.content)
            if isinstance(existing, TaskRunArtefact) and (parsed.product, parsed.type) != (
                existing.product,
                existing.type,
            ):
                raise ArtefactContentValidationError(
                    "task_run content.product and content.type record what ran and cannot be changed by editing"
                )
        with ExitStack() as guard:
            if isinstance(parsed, ReportLink):
                # An edit is a second way to write a link, so it answers to the same invariants
                # under the same lock. Without this a PATCH could point an existing row at the
                # report it sits on, at another team's report, or around a cycle.
                guard.enter_context(
                    SignalReportArtefact.validated_report_link_write(
                        team_id=self.team_id, report_id=str(self.report_id), content=parsed
                    )
                )
            self.content = parsed.model_dump_json()
            update_fields = ["content", "updated_at"]
            if isinstance(parsed, ChannelAssignment):
                self.channel_id = parsed.channel_id
                update_fields.append("channel_id")
            if isinstance(parsed, ReportLink):
                self.link_target_id = parsed.report_id
                update_fields.append("link_target_id")
            self.save(update_fields=update_fields)
        if self.type == SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS:
            self._schedule_autostart_reevaluation(team_id=self.team_id, report_id=str(self.report_id))


class SignalReportSuggestedReviewer(TeamScopedRootMixin, UUIDModel):
    """One reviewer identity from a report's current `suggested_reviewers` artefact, in columns.

    The artefact log stays canonical. It stores the reviewer list as JSON in a `TextField`, so
    asking "which reports name this person?" costs a jsonb cast for every reviewer artefact the
    team ever wrote, and no index can serve it. The inbox asks that question in its default scope,
    on the list and on each section count, so the cost grew with the log rather than with the page.
    These rows answer the same question from an index. A report has one row per identity in its
    newest reviewers artefact, and the rows are rewritten whenever that artefact changes.
    """

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="suggested_reviewer_index")
    # The artefact these rows were derived from, so a reader can tell which version they reflect.
    artefact = models.ForeignKey(SignalReportArtefact, on_delete=models.CASCADE, related_name="+")
    # An entry identifies its person by uuid, by login, or by both — one of the two is always set.
    user_uuid = models.UUIDField(null=True, blank=True)
    # Lowercased on write: GitHub logins are case-insensitive, and both readers look them up with
    # `login.lower()`.
    github_login = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        indexes = [
            # The two reviewer lookups, one per identity kind. `report` is in the index so the
            # list filter reads the report ids without touching the heap.
            models.Index(fields=["team", "user_uuid", "report"], name="signals_sugg_rev_uuid_idx"),
            models.Index(fields=["team", "github_login", "report"], name="signals_sugg_rev_login_idx"),
            # Rewriting a report's rows deletes what is there first.
            models.Index(fields=["report"], name="signals_sugg_rev_report_idx"),
        ]
        verbose_name = "Signal report suggested reviewer"
        verbose_name_plural = "Signal report suggested reviewers"


class SignalReportTask(UUIDModel):
    """Legacy task↔report link. Still the auto-start idempotency gate (an `implementation` row),
    but being migrated out in favour of `task_run` artefacts.

    Auto-start and the manual start-task API write *both* a `relationship="implementation"` row
    here and a `task_run` artefact (`record_implementation_task`). The gate reads this table — see
    `auto_start.py` — because the artefact log is freeform and API-mutable and so can't be trusted
    for a spend-controlling decision. Replacement discovery reads the same rows (`automated_targets`
    in `supersession.py`) to list a report's implementation tasks before it decides which automated
    PRs a new research pass may replace. General task↔report association already lives only in
    artefacts; this table is kept for those two readers during that transition. Once
    `backfill_task_run_artefacts` has converted every legacy row to a `task_run` artefact, both
    readers can switch to the artefact log and this table can be dropped.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="report_tasks")
    task = models.ForeignKey("tasks.Task", on_delete=models.CASCADE, related_name="signal_report_tasks")
    # "implementation" for the rows the gate reads; legacy rows also carry "research" /
    # "repo_selection". Nullable because the brief link-only window allowed unlabelled rows; the
    # backfill maps those to default artefacts.
    relationship = models.CharField(max_length=200, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Signal report task"
        verbose_name_plural = "Signal report tasks"
        constraints = [
            models.UniqueConstraint(fields=["report", "task"], name="unique_signal_report_task"),
        ]
        indexes = [
            # Billing and PR-URL lookups traverse this bridge by report filtered on relationship.
            models.Index(fields=["report", "relationship"], name="signals_report_task_rel_idx"),
        ]


class SignalReportRefund(TeamScopedRootMixin, UUIDModel):
    """One refund per report, ever — the user-facing "Refund" on a billed implementation PR.

    The row freezes everything billing-relevant at refund time: the `billing_path` (decided once
    by the UTC-day rule in `billing.py`, never recomputed), the flat `credits` charge, the
    `pr_url` / `pr_run_created_at` snapshots that make eligibility auditable and the quota offset
    a pure indexed filter on this table, and the billing period bounds the refund was accepted
    in, which the credited-path sync reports to billing. The `report` OneToOne is the concurrency
    backstop — a racing second refund hits its unique constraint.
    """

    class Reason(models.TextChoices):
        PR_INCORRECT = "pr_incorrect", "PR incorrect"
        PR_NOT_USEFUL = "pr_not_useful", "PR not useful"
        DUPLICATE = "duplicate", "Duplicate"
        OTHER = "other", "Other"

    class BillingPath(models.TextChoices):
        # Refund landed on the same UTC day as the first billable PR run: the usage query simply
        # excludes the report, so billing never learns it existed.
        EXCLUDED = "excluded"
        # Refund landed later in the billing period: usage stays truthful and the billing service
        # issues a Stripe customer-balance credit via the dispute endpoint.
        CREDITED = "credited"

    # `objects` (TeamScopedManager) inherited from TeamScopedRootMixin stays fail-closed for
    # explicit user code. `all_teams` is the unscoped sibling for Django framework internals
    # (admin changelist queryset, related-object access, prefetch_related) that must not
    # filter by team. `default_manager_name` routes `_default_manager` / `_base_manager`
    # there. Same pattern as ProductTeamModel — duplicated here because TeamScopedRootMixin
    # doesn't bake it in (most callers don't need it).
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating this
    # table takes no lock on those parents (app-level enforcement only).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # RESTRICT: hard-deleting a report must never silently destroy this financial record (it drives
    # the quota offset and refund audit). Team deletion still cascades in via the team FK above.
    report = models.OneToOneField(SignalReport, on_delete=models.RESTRICT, related_name="refund")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    # Required — the future step-2 refund judge consumes these.
    reason = models.CharField(max_length=20, choices=Reason)
    note = models.TextField(blank=True)
    billing_path = models.CharField(max_length=10, choices=BillingPath)
    # Snapshot of SIGNALS_CREDITS_PER_REPORT_WITH_PR at refund time.
    credits = models.IntegerField()
    pr_url = models.TextField()
    # The first billable PR run's created_at — the billable moment this refund reverses.
    pr_run_created_at = models.DateTimeField()
    # The org's billing period [start, end) the refund was accepted in, frozen at creation. The
    # credited-path sync sends these bounds so billing can compute the credit against the accepted
    # period even when the sync lands after rollover — recomputing bounds at sync time is exactly
    # the drift that loses the credit. Null only on rows created before these fields existed.
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    # Credited path only: what billing actually credited, written back by the sync task.
    # Null until billing responds ($0 is a legitimate synced outcome, e.g. free tier).
    credit_amount_usd = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    billing_synced_at = models.DateTimeField(null=True, blank=True)
    billing_sync_error = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Signal report refund"
        verbose_name_plural = "Signal report refunds"
        default_manager_name = "all_teams"
        indexes = [
            # The quota offset sums credited refunds per org billing period; this makes it a seek.
            models.Index(fields=["team", "billing_path", "pr_run_created_at"], name="signals_refund_path_idx"),
        ]


def signal_report_action_choices() -> Sequence[tuple[str, str | Promise]]:
    return SignalReportAction.ActionType.choices


class SignalReportAction(TeamScopedRootMixin, UUIDModel):
    """One row per (report, user, action type): a person's lightweight interaction with a report.

    Heavier work on a report already leaves person-attributed `SignalReportArtefact` rows (notes,
    dismissals, commits); this table records the interactions too light to be artefacts — opening
    a report, rating it with the thumbs — which otherwise exist only as client-side analytics
    events the backend can never read. The scout inactivity sweep
    (`scout_harness/inactivity.py`) reads both feeds when judging whether a scout's output is
    consumed, and the rows are a durable per-person consumption record future ranking/learning
    can build on.

    Upsert semantics, not a log: one row per (report, user, type), with `count` and `last_at`
    advancing on repeats. The high-volume raw stream (every open, dwell time, rank) stays in
    analytics events; this row is the queryable server-side fact that the interaction happened,
    kept one-row-per-person so it can sit on the sweep's hot path.
    """

    class ActionType(models.TextChoices):
        # A person opened the report's detail view in the inbox UI.
        VIEW = "view"
        # The thumbs rating at the end of the report body ("Was this report useful?").
        FEEDBACK = "feedback"
        SLACK_DISCUSSION = "slack_discussion"
        READ = "read"

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating this
    # table takes no lock on those parents (app-level enforcement only).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="actions")
    # CASCADE, unlike the artefact log's SET_NULL: a row here is evidence that a specific person
    # interacted, so with the person gone it proves nothing and can go with them.
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    type = models.CharField(max_length=20, choices=signal_report_action_choices)
    # Latest-wins detail about the interaction (e.g. the feedback row keeps the most recent
    # sentiment). Never required by readers — the row's existence is the fact that matters.
    metadata = models.JSONField(default=dict, blank=True)
    # Coarse repeat signal, not an exact ledger: bundled rating+note submissions and reordered
    # fire-and-forget requests can move it by one either way. Readers get "roughly how often",
    # never billing-grade counts.
    count = models.PositiveIntegerField(default=1)
    first_at = models.DateTimeField(auto_now_add=True)
    last_at = models.DateTimeField()

    class Meta:
        verbose_name = "Signal report action"
        verbose_name_plural = "Signal report actions"
        default_manager_name = "all_teams"
        constraints = [
            # Also the only index: the sweep's "which of these reports did a person touch since
            # <ts>?" resolves as per-report probes on this, and keeping `last_at` out of any index
            # leaves the hot repeat-view UPDATE eligible for HOT.
            models.UniqueConstraint(fields=["report", "user", "type"], name="signals_report_action_identity"),
        ]

    @classmethod
    def record(
        cls,
        *,
        team_id: int,
        report_id: str,
        user_id: int,
        action_type: "SignalReportAction.ActionType",
        metadata: dict[str, Any] | None = None,
        bump_count: bool = True,
    ) -> None:
        """Upsert one interaction: bump the existing row or create it.

        Update-then-create rather than get_or_create so the common case (a repeat view) is one
        UPDATE; the create's unique-constraint race falls back to the update path.

        ``bump_count=False`` refreshes an existing row (metadata, ``last_at``) without counting
        it as a new interaction — for follow-up requests that amend one the row already counted,
        like the note trailing a thumbs rating. A create still starts at 1.
        """
        now = timezone.now()
        updates: dict[str, Any] = {"last_at": now}
        if bump_count:
            updates["count"] = models.F("count") + 1
        if metadata is not None:
            updates["metadata"] = metadata
        row = cls.objects.for_team(team_id).filter(report_id=report_id, user_id=user_id, type=action_type)
        if row.update(**updates):
            return
        try:
            with transaction.atomic():
                cls.objects.for_team(team_id).create(
                    team_id=team_id,
                    report_id=report_id,
                    user_id=user_id,
                    type=action_type,
                    metadata=metadata or {},
                    last_at=now,
                )
        except IntegrityError:
            row.update(**updates)


class SignalReportCheck(UUIDModel):
    """A forward-looking claim attached to a report: at time T, evaluate this and record the verdict.

    A report and its artefacts are backward-looking — every row says what was already observed.
    This row is the other direction: it holds an expectation plus the time to test it, so a fix that
    quietly did not hold is caught by the coordinator rather than by a person remembering to look.

    Scheduling is deliberately coarse. The coordinator's tick is the only clock, soak windows are
    days, and the check carries its own `next_run_at` rather than deriving one from a merged pull
    request — plenty of fixes land with no pull request to date the window from.

    Enabled Monitoring anchors pending checks to the implementation-complete timestamp. Resolved
    reports execute no checks, even when a legacy row still carries an active schedule.

    Terminal statuses are final. A check that passed, failed, errored out, ended inconclusive,
    expired, or was cancelled is never rescheduled; the author writes a new check instead, so a result artefact always refers
    to a row whose state explains it.
    """

    class Kind(models.TextChoices):
        # One bounded query, one comparison, no sandbox.
        METRIC_THRESHOLD = "metric_threshold"
        # One scout run, closed by `scout-check-record-result`. For a claim no single number
        # settles, which is most of the inbox: a resolved error-tracking report needs its issue
        # looked up and its recent events read, not a threshold compared.
        AGENT = "agent"

    class Status(models.TextChoices):
        # Written while its report was still open, so it carries a soak rather than a date and
        # waits for Monitoring. Not due, not expired, and not terminal: Monitoring entry
        # transition arms it into ACTIVE (`report_check_authoring.arm_pending_checks`).
        PENDING = "pending"
        ACTIVE = "active"
        PASSED = "passed"
        FAILED = "failed"
        ERRORED = "errored"
        # The runs worked but could not settle the claim. `last_outcome_reason` says why.
        INCONCLUSIVE = "inconclusive"
        EXPIRED = "expired"
        CANCELLED = "cancelled"

    # The two statuses a check can still produce a verdict from. Both count against the per-report
    # cap, because a pending check is one the report has already committed to running.
    OPEN_STATUSES = (Status.PENDING, Status.ACTIVE)

    class Outcome(models.TextChoices):
        PASSED = "passed"
        FAILED = "failed"
        ERRORED = "errored"
        INCONCLUSIVE = "inconclusive"

    class InconclusiveReason(models.TextChoices):
        # The data can arrive later: a rollout lag, a soak not complete, too few samples so far.
        AWAITING_DATA = "awaiting_data"
        # The data the check needs is not captured, so waiting does not help.
        UNMEASURABLE = "unmeasurable"
        # Only a person or another environment can do it: a device, SSH, staging, a test suite.
        NEEDS_MANUAL_VERIFICATION = "needs_manual_verification"
        # No merged fix or deploy time defines a post-fix window.
        NO_FIX_TO_MEASURE = "no_fix_to_measure"

    # Environment-scoped, not project-scoped. `SignalReport` stores the environment's own team, and a
    # check has to sit on the same team as its report or the report's reads never find it and its
    # result artefacts land on a team the report does not have. So no `RootTeamMixin` (its save()
    # canonicalizes the team to the parent), and `EnvironmentScopedManager` filters by the literal id
    # callers pass through `objects.for_team(team_id)`.
    objects = EnvironmentScopedManager()
    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating this
    # table takes no lock on those parents (app-level enforcement only).
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="checks")
    title = models.CharField(max_length=MAX_CHECK_TITLE_LENGTH)
    rationale = models.TextField(blank=True, default="")
    kind = models.CharField(max_length=30, choices=Kind)
    # Validated against the kind's pydantic model at every write (see `report_checks.parse_check_config`).
    config = models.JSONField(default=dict, db_default={})
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, db_constraint=False, null=True, blank=True, related_name="+"
    )

    next_run_at = models.DateTimeField()
    measurement_start_at = models.DateTimeField(null=True, blank=True)
    # Each check's Monitoring window, anchored to implementation completion.
    soak_minutes = models.PositiveIntegerField(null=True, blank=True)
    # Null means one-shot. A recurring check re-arms at this interval until it runs out of runs or
    # reaches its expiry.
    run_interval_minutes = models.PositiveIntegerField(null=True, blank=True)
    runs_remaining = models.PositiveIntegerField(default=1)
    expires_at = models.DateTimeField()
    monitoring_fallback_expires_at = models.DateTimeField(null=True, blank=True)
    monitoring_dispatch_after = models.DateTimeField(null=True, blank=True)
    legacy_monitoring_attempt_id = models.UUIDField(null=True, blank=True)

    status = models.CharField(max_length=20, choices=Status, default=Status.ACTIVE)
    consecutive_errors = models.PositiveIntegerField(default=0)
    # Consecutive `awaiting_data` verdicts. Kept apart from `consecutive_errors`, because a run that
    # waits on data did its job and must not spend the error budget.
    consecutive_inconclusive = models.PositiveIntegerField(default=0, db_default=0)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_outcome = models.CharField(max_length=20, choices=Outcome, null=True, blank=True)
    # Set only when `last_outcome` is `inconclusive`.
    last_outcome_reason = models.CharField(max_length=30, choices=InconclusiveReason, null=True, blank=True)
    # When an `agent` check's scout run was dispatched, cleared as soon as a verdict is recorded.
    # It is what makes the dispatch closable: `scout-check-record-result` refuses a check no run is
    # waiting on, and the coordinator reads a stale value as a run that ended without answering.
    # Always null on a `metric_threshold` check, which is measured in the tick that collects it.
    dispatched_at = models.DateTimeField(null=True, blank=True)

    # Attribution, same columns and meaning as the artefact log's.
    actor_kind = models.CharField(max_length=10, choices=SignalActorKind, null=True, blank=True)
    actor_agent = models.CharField(max_length=200, null=True, blank=True)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, db_constraint=False, null=True, blank=True, related_name="+"
    )
    task = models.ForeignKey(
        "tasks.Task", on_delete=models.SET_NULL, db_constraint=False, null=True, blank=True, related_name="+"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal report check"
        verbose_name_plural = "Signal report checks"
        default_manager_name = "all_teams"
        indexes = [
            # The coordinator's due scan is the only fleet-wide read: `status = active AND
            # next_run_at <= now()` ordered by `next_run_at`. Partial, so the index holds only the
            # rows still waiting rather than every check ever written.
            models.Index(
                fields=["next_run_at"],
                condition=models.Q(status="active"),
                name="signals_check_due_idx",
            ),
            # The per-report read behind the detail view and the report list's summary.
            models.Index(fields=["report", "status"], name="signals_check_report_idx"),
        ]

    @property
    def is_terminal(self) -> bool:
        return self.status not in self.OPEN_STATUSES


class SignalReportMonitoringAttempt(UUIDModel):
    # Attempt evidence belongs to the report's environment, not its canonical project.
    objects = EnvironmentScopedManager()

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="monitoring_attempts")
    monitoring_started_at = models.DateTimeField()
    check_versions = models.JSONField(default=dict)
    aggregation_state = models.CharField(max_length=24, choices=MonitoringAggregation, null=True, blank=True)
    aggregation_result_ids = models.JSONField(null=True, blank=True)
    aggregation_cancelled_check_count = models.IntegerField(null=True, blank=True)
    aggregation_reason = models.TextField(null=True, blank=True)
    aggregation_checked_at = models.DateTimeField(null=True, blank=True)
    assessment_requested_at = models.DateTimeField(null=True, blank=True)
    research_requested_at = models.DateTimeField(null=True, blank=True)
    research_processed_at = models.DateTimeField(null=True, blank=True)
    research_next_attempt_at = models.DateTimeField(null=True, blank=True)
    tracker_issue_close_requested_at = models.DateTimeField(null=True, blank=True)
    tracker_issue_close_processed_at = models.DateTimeField(null=True, blank=True)
    tracker_issue_close_next_attempt_at = models.DateTimeField(null=True, blank=True)
    close_pr_on_resolve = models.BooleanField(null=True, blank=True)
    # The person who completed the implementation. The automatic transition out of Monitoring names them,
    # because nobody makes that transition by hand.
    credited_user = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    credited_user_source = models.CharField(max_length=16, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["report", "monitoring_started_at"], name="signals_attempt_period_uniq")
        ]
        indexes = [
            models.Index(
                models.F("tracker_issue_close_next_attempt_at").asc(nulls_first=True),
                models.F("tracker_issue_close_requested_at"),
                models.F("id"),
                condition=models.Q(
                    tracker_issue_close_requested_at__isnull=False, tracker_issue_close_processed_at__isnull=True
                ),
                name="signals_pending_tracker_close",
            ),
            models.Index(
                models.F("research_next_attempt_at").asc(nulls_first=True),
                models.F("research_requested_at"),
                models.F("id"),
                condition=models.Q(research_requested_at__isnull=False, research_processed_at__isnull=True),
                name="signals_pending_research",
            ),
        ]


class SignalReportMonitoringResult(UUIDModel):
    class EvidenceStatus(models.TextChoices):
        SUFFICIENT = "sufficient"
        INSUFFICIENT = "insufficient"
        UNSUPPORTED = "unsupported"
        ERRORED = "errored"

    objects = EnvironmentScopedManager()

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    report = models.ForeignKey(SignalReport, on_delete=models.CASCADE, related_name="monitoring_results")
    attempt = models.ForeignKey(SignalReportMonitoringAttempt, on_delete=models.CASCADE, related_name="results")
    report_check = models.ForeignKey(SignalReportCheck, on_delete=models.CASCADE, related_name="monitoring_results")
    submission_id = models.UUIDField()
    definition_version = models.CharField(max_length=64)
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    evaluated_at = models.DateTimeField()
    outcome = models.CharField(max_length=20, choices=SignalReportCheck.Outcome)
    evidence_status = models.CharField(max_length=20, choices=EvidenceStatus)
    evidence_reason = models.TextField()
    expectation_matches = models.BooleanField(null=True)
    explanation = models.TextField()
    evidence_refs = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "report_check", "submission_id"], name="signals_result_submission_uniq"
            ),
            models.UniqueConstraint(
                fields=["attempt", "report_check"],
                condition=models.Q(outcome__in=["passed", "failed"]),
                name="signals_result_verdict_uniq",
            ),
        ]


class SignalReviewerExclusion(TeamScopedRootMixin, UUIDModel):
    """A standing instruction that keeps one person off automatic reviewer selection in one area.

    The instruction applies to every automatic writer and does not expire. A person revokes it, and
    every change appends a `SignalReviewerExclusionRevision`, so the row holds the current state and
    the revisions hold its history.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # The subject is always a PostHog user. The login is a snapshot for display and telemetry, never an identity.
    subject_user_uuid = models.UUIDField()
    subject_github_login = models.CharField(max_length=100, null=True, blank=True)
    # An empty repository covers every repository. A path prefix narrows a repository to one subtree.
    repository = models.CharField(max_length=200, blank=True, default="")
    path_prefix = models.CharField(max_length=500, blank=True, default="")
    instruction = models.TextField()
    status = models.CharField(max_length=10, choices=Status, default=Status.ACTIVE)
    revision = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        indexes = [models.Index(fields=["team", "status"], name="signals_rev_excl_status_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(path_prefix="") | ~models.Q(repository=""),
                name="signals_rev_excl_path_needs_repo",
            ),
            # One active instruction per person and area, so a retried create cannot leave a twin
            # that stays active after the other is revoked.
            models.UniqueConstraint(
                fields=["team", "subject_user_uuid", "repository", "path_prefix"],
                condition=models.Q(status="active"),
                name="signals_rev_excl_active_user_uniq",
            ),
        ]


class SignalReviewerExclusionRevision(TeamScopedRootMixin, UUIDModel):
    """One append-only revision of a `SignalReviewerExclusion`, with the person who made it."""

    class Action(models.TextChoices):
        CREATED = "created", "Created"
        REVISED = "revised", "Revised"
        REVOKED = "revoked", "Revoked"

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    exclusion = models.ForeignKey(SignalReviewerExclusion, on_delete=models.CASCADE, related_name="revisions")
    revision = models.PositiveIntegerField()
    action = models.CharField(max_length=10, choices=Action)
    subject_user_uuid = models.UUIDField()
    subject_github_login = models.CharField(max_length=100, null=True, blank=True)
    repository = models.CharField(max_length=200, blank=True, default="")
    path_prefix = models.CharField(max_length=500, blank=True, default="")
    instruction = models.TextField()
    status = models.CharField(max_length=10, choices=SignalReviewerExclusion.Status)
    actor = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [models.UniqueConstraint(fields=["exclusion", "revision"], name="signals_rev_excl_revision_uniq")]


# ── Signals scout (headless cross-source explorer) ──────────────────────────────
#
# Core tables backing the Signals scout:
#   - SignalScoutConfig: per-team binding (one row per team).
#   - SignalScoutRun:    bridge from a `tasks.TaskRun` to its scout-domain context.
#                        Mirrors `SignalReportTask` (1:1 to TaskRun instead of N:1
#                        to Task because scout runs are per-execution, not per-task).
#                        Status, timing, error, chat-log all live on `TaskRun`;
#                        findings live on emitted `Signal`/`SignalReport` rows.
#   - SignalScratchpad:  working notes the scout reads in future runs.
#   - SignalScoutNote:   steering notes humans/agents leave for scouts to read.


def default_scout_write_scopes() -> list[str]:
    from posthog.temporal.oauth import (  # noqa: PLC0415 — keeps the token module off the models import path
        SCOUT_DEFAULT_WRITE_SCOPES,
    )

    return sorted(SCOUT_DEFAULT_WRITE_SCOPES)


DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY = 3


class SignalScoutConfig(ModelActivityMixin, TeamScopedRootMixin, UUIDModel):
    """One row per (team, scout skill): schedule + emit posture for a scout skill.

    This row is what makes a skill a scout, so a scout may carry any valid skill name.

    Changes are activity-logged (they drive spend). Team-level participation in the
    dogfood program is gated by the `signals-scout` flag at the coordinator, not here.
    """

    # ModelActivityMixin only logs deletes when this is set.
    activity_logging_on_delete = True

    class Status(models.TextChoices):
        """Lifecycle states a writer deliberately moves a scout between.

        Deliberately small: only states that change what the scheduler does belong here.
        Windowed assessments (engagement, cold-start newness, a failing-but-not-tripped
        streak) are derived at read time, never persisted as a status.
        """

        ACTIVE = "active", "Active"
        # Warned by a system writer. Still scheduled; whether the warning later advances to a
        # pause depends on its reason (an `ignored` warning pauses after a grace period, a
        # `no_output` one only ever warns). A state rather than a notification so the sweep
        # that sets it is idempotent and any human touch has something concrete to clear.
        PENDING_PAUSE = "pending_pause", "Pending pause"
        PAUSED_BY_SYSTEM = "paused_by_system", "Paused by system"
        # A human switched the scout off. No system writer may resume or re-pause it.
        PAUSED_BY_USER = "paused_by_user", "Paused by user"

    class PauseReason(models.TextChoices):
        """Why a system writer paused (or warned) a scout.

        Each value also identifies the writer that owns the pause: a system writer may only
        clear or overwrite a pause carrying its own reason (`transition_status_by_system`),
        which is what keeps independent pause mechanisms from undoing each other.
        """

        NO_OUTPUT = "no_output", "No output"
        IGNORED = "ignored", "Ignored"
        REPEATED_FAILURES = "repeated_failures", "Repeated failures"
        TRIAL_SCOUT_LIMIT = "trial_scout_limit", "Free trial scout limit"
        # PostHog retired the scout this config runs: its canonical skill declared a sunset that
        # has passed, or it left the fleet on disk altogether. Owned by the retirement pass
        # (`scout_harness/deprecation.py`) alone, so no other system writer resumes a scout that
        # no longer exists, and the roster has a state to render instead of a row that looks
        # healthy and never runs.
        RETIRED = "retired", "Retired"
        # The background lane stopped managing this scout and paused it. Owned by the background
        # coordinator alone, so no other system writer resumes a scout nobody set up.
        BACKGROUND_REMOVED = "background_removed", "Background removed"

    class ManagedBy(models.TextChoices):
        """Who controls this scout now.

        `background` marks a row the background lane created without a person asking, so the
        background coordinator may still change or pause it. Any human edit through the config API
        moves the row to `team`, and from then on only the team changes it.
        """

        TEAM = "team", "Team"
        BACKGROUND = "background", "Background"

    class NetworkAccess(models.TextChoices):
        """What the scout's sandbox can reach over the network during a run.

        `trusted` maps to the Tasks sandbox `TRUSTED` level (the platform's default
        trusted-domain allowlist); `full` maps to `FULL` (unrestricted egress). Room is
        deliberately left for a `custom` choice carrying a user-supplied domain allowlist
        later — mirror the Tasks `SandboxEnvironment.NetworkAccessLevel` vocabulary when
        adding it so the mapping in the runner stays one-to-one.
        """

        TRUSTED = "trusted", "Trusted domains only"
        FULL = "full", "Full"

    class PrecheckOutcome(models.TextChoices):
        """The outcome of one scheduled pre-check (`scout_harness/precheck.py`)."""

        RUN = "run", "Run"
        SKIP = "skip", "Skip"
        # The query failed, so the scout ran as if it had no pre-check.
        ERROR = "error", "Error"

    class SpendLimitWindow(models.TextChoices):
        """The rolling window `spend_limit_usd` covers: the trailing 24 hours, 7 days, or 30 days.

        Rolling rather than calendar windows, so a limit has no time zone or month boundary.
        """

        DAY = "day", "Day"
        WEEK = "week", "Week"
        MONTH = "month", "Month"

    # The `status` side of the `enabled` dual-write: a scout in one of these statuses is
    # scheduled by the coordinator. `pending_pause` still runs; the warning is not a pause.
    RUNNABLE_STATUSES = (Status.ACTIVE, Status.PENDING_PAUSE)

    # The pause reasons the inactivity sweep owns (`scout_harness/inactivity.py`): `no_output`
    # for a scout that surfaced nothing, `ignored` for one whose output nobody picked up. On the
    # model rather than the sweep because the update serializer also reads them: a human
    # re-enable of a pause carrying one of these emits the sweep's false-positive metric
    # (`signals_scout_auto_pause_reverted`).
    INACTIVITY_PAUSE_REASONS = (PauseReason.NO_OUTPUT, PauseReason.IGNORED)

    # How long a scout is treated as provisional after creation or a human re-enable, during
    # which system writers should leave it alone (`in_cold_start_grace`).
    COLD_START_GRACE = timedelta(days=14)

    # Bounds on `tags`. Tags are a grouping aid over a fleet an org can only grow so far, not a
    # taxonomy — the caps keep the column small and the fleet filter's option list scannable.
    MAX_TAGS = 10
    MAX_TAG_LENGTH = 50

    # Cap on `display_name`. Generous rather than tight: the name is prose a person writes, and
    # every surface truncates it anyway, so the limit only has to stop a pasted document.
    MAX_DISPLAY_NAME_LENGTH = 200

    # `objects` (TeamScopedManager) inherited from TeamScopedRootMixin stays fail-closed for
    # explicit user code. `all_teams` is the unscoped sibling for Django framework internals
    # (admin changelist queryset, related-object access, prefetch_related) that must not
    # filter by team. `default_manager_name` routes `_default_manager` / `_base_manager`
    # there. Same pattern as ProductTeamModel — duplicated here because TeamScopedRootMixin
    # doesn't bake it in (most callers don't need it).
    all_teams = models.Manager()  # noqa: DJ012

    # No single-column index: the constraint and index below both lead with team_id,
    # so a team-scoped read is already served.
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_scout_configs",
        db_index=False,
    )
    # The LLMSkill this row references (controlling only its scheduling /
    # enablement, not the skill itself). The coordinator auto-creates a
    # row when it discovers a scout skill on a participating team, so a user authoring
    # `signals-scout-foo` gets a row (on the default schedule) on the next tick. A bare-named
    # skill is registered through the scout create endpoint instead.
    skill_name = models.CharField(max_length=200)
    rubrics = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Saved evaluation criteria and the latest background rubric proposal.",
    )
    # What a person calls this scout, kept exactly as typed — spaces, capitalization, acronyms.
    # `skill_name` above stays the identity every other row keys on, so a rename touches only this
    # column. Blank means "no name of its own": every surface then derives a label from the slug.
    display_name = models.CharField(
        max_length=MAX_DISPLAY_NAME_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text="Name shown in the UI. Does not change the skill name. Leave blank to use the default name.",
    )
    # Derived from `status` (`enabled = status in RUNNABLE_STATUSES`), but kept as a real
    # column because the coordinator filters on it at SQL level and the warehouse mirrors it.
    # `save` reconciles the pair for writers that only set one side; a DB constraint backstop
    # is deferred to a follow-up migration (see Meta.constraints) so rolling deploys with
    # enabled-only writers still in flight don't break.
    enabled = models.BooleanField(default=True, db_default=True)
    # Source of truth for the scout's lifecycle. Two of the four states pause scheduling; who
    # set the pause is the state itself (`paused_by_user` vs `paused_by_system`), not a
    # side-channel field, because the two must behave differently: the system may resume its
    # own pauses but must never touch a human's.
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_default=Status.ACTIVE,
    )
    # `db_default` alongside `default` keeps the AddField non-blocking and the column populated for
    # writers that don't know about it yet.
    managed_by = models.CharField(
        max_length=20,
        choices=ManagedBy.choices,
        default=ManagedBy.TEAM,
        db_default=ManagedBy.TEAM,
    )
    # The activity band that sampled this project into the background lane. `None` for a
    # hand-picked `team_ids` project and for every `team`-managed row that the band lane never made.
    background_band = models.PositiveSmallIntegerField(null=True, blank=True)
    # How many background runs in a row nobody engaged with. The coordinator multiplies the band
    # interval by `background.backoff.factor` once per level, so `run_interval_minutes` keeps the
    # nominal cadence. `None` means level 0. Read only while the row is `managed_by=background`.
    background_backoff_level = models.PositiveSmallIntegerField(null=True, blank=True)
    # Set only alongside `pending_pause` / `paused_by_system`; see `PauseReason`.
    pause_reason = models.CharField(
        max_length=20,
        choices=PauseReason.choices,
        null=True,
        blank=True,
    )
    # When `status` last changed. Bookkeeping that rides along with the logged status change
    # itself, so it is excluded from activity logging. Null until the first transition;
    # `created_at` anchors the cold-start grace window for rows that never transitioned.
    status_changed_at = models.DateTimeField(null=True, blank=True)
    # Who last moved `status`, when a human did (through the config API). Null for system
    # transitions, unattributed writes, and rows whose status never changed. The enum already
    # says whether a pause is human or system; this adds WHO for human actions and tells a
    # human re-enable apart from a system resume. Who last edited anything else on the row
    # stays the activity log's job. `db_constraint=False` because posthog_user is a hot table
    # and adding the FK constraint would lock it; integrity is app-level only, like the
    # constraint-free path recommended for hot-table FKs. `db_index=False` because nothing
    # queries by attribution (it is read per-row) and the FK's default index would otherwise
    # be built non-concurrently inside the migration.
    status_changed_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    # Opt-out from the inactivity sweep (`scout_harness/inactivity.py`) — a watchdog whose whole
    # value is staying quiet (health checks, inbox validation) is *supposed* to surface nothing
    # most weeks, so silence must never read as waste. Only ever set explicitly: a re-enable of a
    # swept scout relies on the `in_cold_start_grace` re-anchor for its fresh window instead of
    # minting permanent immunity. `db_default` alongside `default` keeps the AddField
    # non-blocking and the column populated for writers that don't know about it yet.
    auto_pause_exempt = models.BooleanField(default=False, db_default=False)
    # Keep user exemptions when a canonical scout stops being operational.
    auto_pause_exempt_by_role = models.BooleanField(default=False, db_default=False)
    # Dry-run vs emit. Defaults emit-on so a freshly authored scout is live from its first
    # tick. Flip to False for dry-run — the scout runs and logs but `emit_finding` writes
    # nothing — to validate it on a team before its findings reach the inbox.
    emit = models.BooleanField(default=True, db_default=True)
    # Minutes between runs. Without a cron schedule, the coordinator dispatches this scout when
    # `last_run_at is None or now - last_run_at >= run_interval_minutes`. Deterministic —
    # no sampling. Floor of 30 keeps one scout from monopolizing the worker pool and matches the
    # tightest cadence the UI offers (RUN_INTERVAL_OPTIONS); default
    # 1440 = every 24 hours. Ceiling 43200 = 30 days. `PositiveIntegerField` (int4) not
    # `PositiveSmallIntegerField` (smallint, max 32767) so the documented 30-day ceiling fits.
    # Default chosen for run economics: most runs close out without a finding, so a tighter
    # cadence mostly pays to re-confirm "nothing new"; a daily cadence cuts per-scout spend
    # materially with negligible detection latency for non-spike findings. The flag's
    # `enabled_interval_minutes` can still override this per launch posture, and any scout is
    # tunable per row via the config API.
    run_interval_minutes = models.PositiveIntegerField(
        default=1440,
        db_default=1440,
        validators=[MinValueValidator(30), MaxValueValidator(43200)],
    )
    # What the scout's sandbox can reach over the network. The runner maps this to the Tasks
    # sandbox environment the run is provisioned into: `trusted` (default) keeps runs on the
    # platform's trusted-domain allowlist, `full` lifts the restriction for scouts whose skill
    # needs arbitrary external reads (docs, papers, status pages). Deliberately NOT excluded
    # from activity logging — flipping a scout to full network is a security-relevant change.
    # `db_default` alongside `default` keeps the AddField non-blocking and the column
    # populated for writers that don't know about it yet.
    network_access = models.CharField(
        max_length=20,
        choices=NetworkAccess.choices,
        default=NetworkAccess.TRUSTED,
        db_default=NetworkAccess.TRUSTED,
    )
    # Optional agent-model pin for this scout's runs, e.g. `claude-opus-4-5`. Null keeps the
    # normal resolution chain (the `scouts-model-selection` experiment gate, then the pipeline
    # runtime pin, then the agent-server default). Honored at dispatch only while the
    # `scouts-model-config` flag is on for the team, so a stored value is inert outside the
    # dogfood — the flag is the kill switch, which is why the value itself is not cleared when
    # the flag goes off. Free-form rather than a choices list: the model catalog changes
    # without deploys, and `model_selection` already treats an unroutable id defensively.
    model = models.CharField(max_length=200, null=True, blank=True)
    custom_image_id = models.UUIDField(null=True, blank=True)
    # Optional destinations for each finding or report this scout emits. Kept as a typed JSON object at
    # the API boundary so adding another destination does not require another pair of nullable
    # config columns. A Slack destination is active only when its integration and a target — a channel,
    # or a member to DM — are present; the UI may persist the integration first while the user chooses.
    output_destinations = models.JSONField(default=dict, db_default={})
    # Free-form labels for grouping the fleet ("revenue", "on-call", "experimental"). Normalized
    # to lowercase and deduped at the API boundary, so a tag means the same thing whoever typed
    # it. No GIN index: every read is already scoped to one team, and a team holds at most a
    # couple of dozen scouts, so `tags && ARRAY[...]` runs over a handful of rows.
    # `null=True` only so the AddField could land without a NOT NULL rewrite — the migration
    # backfilled existing rows with `{}` and every write path sends a list, so NULL carries no
    # meaning. Read through `tag_list` rather than this column so that stays an implementation
    # detail instead of leaking a nullable `tags` into the API and its generated clients.
    tags = ArrayField(
        models.CharField(max_length=MAX_TAG_LENGTH),
        default=list,
        null=True,
        blank=True,
    )
    # Optional JSON Schema (draft 2020-12, object-rooted) describing one structured record this
    # scout produces via `scout-record-output`. Null = the channel is off: the record endpoint
    # fails closed and the run prompt renders no structured-output section. Records land solely
    # as `$scout_structured_output` events in the project, so the channel also requires `emit`
    # (a dry-run scout has nowhere to record to). Serializer-validated (must compile as a
    # schema, bounded size) — this field is only written through the config API. The schema
    # describes ONE record; cardinality is the scout's call (one record per run, one per judged
    # entity, ...), so no separate mode enum is stored.
    structured_output_schema = models.JSONField(null=True, blank=True)
    # MCP gateway servers (UUIDs as strings) this scout's runs may mount, chosen from the
    # connections members shared to the whole team. Selection is per scout: the runner
    # snapshots it onto the task, and provisioning mounts only the team-scoped grants on the
    # listed servers, so an empty list mounts none. Personal grants never back a scout run,
    # which keeps runs identical no matter who created or edits the scout. Stale or unknown
    # ids simply never match a grant.
    # Deliberately NOT excluded from activity logging, because changing which external tools
    # a scout reaches is a security-relevant change, like `network_access`.
    mcp_gateway_server_ids = models.JSONField(default=list, db_default=[])
    # GitHub repositories (`organization/repository`) this scout's runs clone into their sandbox.
    # Empty (the default) keeps a run repo-less, which is right for a scout that only reads the
    # project over MCP. A code scout pins the repos it needs so the agent starts with a working
    # tree it can grep, build, and test instead of reading files one `gh api` call at a time.
    # Pinning does not change the credential posture: a scout run always asks to be downscoped to
    # a read-only GitHub token, and provisioning honors that whether or not the run clones, so a
    # pin buys a checkout and never write access. Validated at the API boundary against the repos
    # the team's GitHub installation can actually reach, so an unreachable pin is refused on save
    # rather than discovered as a clone failure mid-run.
    # Deliberately NOT excluded from activity logging, because which code a scout reads is a
    # security-relevant change, like `network_access`.
    repositories = ArrayField(
        models.CharField(max_length=255),
        default=list,
        db_default=[],
        blank=True,
    )
    # User-facing write scopes this one scout holds, on top of the fleet-wide posture every scout
    # carries. Plain scope strings (`["dashboard:write", "insight:write"]`), so adding a grantable
    # object later is one allowlist entry rather than a new column. A new row starts with
    # `SCOUT_DEFAULT_WRITE_SCOPES`. Empty means the scout reads the project and writes only its own
    # findings and memory.
    # Validated against `SCOUT_GRANTABLE_WRITE_SCOPES` at the API boundary and intersected against
    # it again when a run's token is minted, so a stored grant cannot widen a token past the
    # allowlist. Deliberately NOT excluded from activity logging, and gated in the config API to the
    # scout's acting user and project admins: this field decides what an unattended agent may change
    # in the project. A dry run (`emit=False`) ignores it, so a preview never mutates the project.
    write_scopes = models.JSONField(default=default_scout_write_scopes, db_default=[])
    # Report action kinds (`ReportTaskActionKind` values) this scout may start through the report
    # actions endpoint, which refuses every other sandbox request. Empty by default. Validated
    # against `SCOUT_GRANTABLE_REPORT_ACTIONS` at the API boundary and again at the endpoint, so
    # `get_it_merged` can never be granted. Gated and activity-logged like `write_scopes`, and for
    # the same reason. A dry run ignores it.
    report_actions = models.JSONField(default=list, db_default=[])
    # How many report actions this scout may start in a rolling 24 hours, across all its runs.
    # A scout acts as a person, so the per-user throttles cannot be what bounds it.
    max_report_actions_per_day = models.SmallIntegerField(
        default=DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY, db_default=DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY
    )
    # How many messages this scout may send through its routes in a rolling 24 hours. Null uses the
    # project default, `0` stops sending and keeps the routes. Resolved against the flag payload's
    # ceiling by `message_routes.resolve_scout_message_cap`, so a stored value above it is clamped.
    # Gated in the config API like the routes, because it widens how often the scout interrupts people.
    max_messages_per_day = models.SmallIntegerField(null=True, blank=True)
    # Optional cap on what this scout spends in a rolling window, in USD. Soft: it is checked before a
    # run starts and never during one, so a scout can go over by the cost of one run. Set together
    # with `spend_limit_window` or not at all, which the config API enforces. Read through
    # `scout_harness/spend_limits.py`, shared by the coordinator and the off-schedule run gates.
    spend_limit_usd = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    spend_limit_window = models.CharField(max_length=10, choices=SpendLimitWindow.choices, null=True, blank=True)
    # Opt-in guard on the lifecycle fields (`enabled`, `emit`, deletion, and this flag). Off by
    # default, so the fleet keeps the plain `signal_scout:write` bar. On, only the scout's
    # resolved acting user or a project admin may pause, resume, switch to dry run, or delete it
    # — the same bar `write_scopes` clears, and for the same reason: a project-wide scope is held
    # by people and by unattended agents alike, and pausing is unbounded while resuming passes
    # the enabled-scout cap, so one bulk write can silence a fleet that cannot be restored in one
    # step. It never blocks a system transition: an inactivity sweep or the failure breaker still
    # pauses a locked scout.
    lifecycle_locked = models.BooleanField(default=False, db_default=False)
    allowed_mcp_tools = models.JSONField(null=True, blank=True)
    tool_preset = models.CharField(max_length=64, null=True, blank=True)
    # Optional five-field cron expression anchoring runs to wall-clock slots (e.g. "30 9 * * *",
    # "0 9,17 * * *", "0 9 * * 1-5"). Takes precedence over the rolling `run_interval_minutes`
    # when set. The coordinator evaluates it in `team.timezone`, so scheduled times follow
    # daylight-saving changes without storing a second timezone on every scout config.
    # Serializer-validated (croniter + a 30-minute minimum gap between occurrences, matching
    # the interval floor) — this field is only written through the config API.
    run_cron_schedule = models.CharField(max_length=100, null=True, blank=True)
    # Stamped by the config serializers only when a schedule field (`run_interval_minutes`,
    # `run_cron_schedule`) actually changes. The coordinator anchors the cron due-check on this
    # (not `updated_at`, which every save bumps) so an unrelated emit/enabled toggle can never
    # defer an already-overdue scheduled run. Null on rows whose schedule was never edited —
    # `created_at` anchors those.
    schedule_changed_at = models.DateTimeField(null=True, blank=True)
    # Optional HogQL query a scheduled run evaluates before it starts (`scout_harness/precheck.py`).
    # No rows, or a single false value, skips the run, so a scout that watches something rare can
    # run often and pay for a sandbox only when there is something new. `{since}` and `{now}` are
    # bound as HogQL placeholders, and `{interval_minutes}` is the scout's schedule interval. Null
    # falls back to the default its canonical skill ships, if any (`scout-precheck-query`).
    precheck_query = models.TextField(null=True, blank=True)
    # Turns off both `precheck_query` and the skill default, so every due tick runs the scout.
    precheck_disabled = models.BooleanField(default=False, db_default=False)
    # The latest scheduled pre-check, written by `evaluate_scout_precheck`. A skip creates no run
    # row, so these fields are the only stored trace that a gated scout still checks its surface.
    last_precheck_at = models.DateTimeField(null=True, blank=True)
    last_precheck_outcome = models.CharField(max_length=16, choices=PrecheckOutcome.choices, null=True, blank=True)
    last_precheck_row_count = models.IntegerField(null=True, blank=True)
    # Stamped by the coordinator after each dispatch; drives the due-check. Written every
    # run, so it is excluded from activity logging (see field_exclusions below).
    last_run_at = models.DateTimeField(null=True, blank=True)
    # Failure-streak circuit breaker over this lane's run outcomes, maintained by the runner:
    # bumped on a failed run, zeroed on a successful one. At the threshold
    # `failure_streak_pause_threshold` derives from this lane's own schedule, the runner pauses it
    # (`transition_status_by_system`, `repeated_failures`) and the
    # coordinator holds it to one probe per `AUTO_PAUSE_PROBE_INTERVAL_S`. Without it a lane
    # that can never succeed re-dispatches forever, taking a full-length sandbox lease per
    # interval to produce nothing. Written on every run, so it is excluded from activity
    # logging like `last_run_at`; the pause itself logs through `status` like any other.
    consecutive_failure_count = models.PositiveIntegerField(default=0, db_default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Who last flipped `enabled` on. Tracked because enablement drives spend.
    enabled_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    # Which product created this scout and which of its objects the scout belongs to. Signals owns
    # scouts, but another product can stand one up for one of its own objects (Replay Vision creates
    # one per scanner), and that product needs to find its scouts again, authorize reads against the
    # owning object, and clean up when the object goes. Same `(source_product, source_id)` shape the
    # rest of Signals uses for cross-product provenance. Null for a scout a person created directly.
    source_product = models.CharField(max_length=100, choices=signal_source_product_choices, null=True, blank=True)
    source_id = models.CharField(max_length=200, null=True, blank=True)

    class Meta:
        verbose_name = "Signal scout config"
        verbose_name_plural = "Signal scout configs"
        default_manager_name = "all_teams"
        indexes = [
            # The owning product's lookup: "which scouts belong to this object of mine".
            models.Index(fields=["team", "source_product", "source_id"], name="scout_config_source_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["team", "skill_name"], name="unique_scout_config_per_team_skill"),
            # Backstop for the dual-write in `save`: added NOT VALID + validated (0080–0082)
            # only after the 0077 deploy fully rolled, because enforcing it in the same deploy
            # that introduced the dual-write would break not-yet-replaced instances that still
            # write `enabled` alone.
            models.CheckConstraint(
                name="scout_config_enabled_matches_status",
                condition=models.Q(enabled=True, status__in=["active", "pending_pause"])
                | models.Q(enabled=False, status__in=["paused_by_system", "paused_by_user"]),
            ),
            models.CheckConstraint(
                name="scout_config_pause_reason_matches_status",
                condition=models.Q(status__in=["pending_pause", "paused_by_system"], pause_reason__isnull=False)
                | models.Q(status__in=["active", "paused_by_user"], pause_reason__isnull=True),
            ),
        ]

    def clean(self) -> None:
        # Django admin saves through the model form and not the config API, so the pair rule the
        # update serializer enforces is repeated here. Half a pair reads as "no limit" at run time.
        super().clean()
        if (self.spend_limit_usd is None) != (self.spend_limit_window is None):
            raise DjangoValidationError("Set spend_limit_usd and spend_limit_window together, or clear both.")
        if self.spend_limit_usd is not None and self.spend_limit_usd <= 0:
            raise DjangoValidationError({"spend_limit_usd": "The spend limit must be more than zero."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep the `enabled` / `status` pair consistent for writers that only set one side.

        `status` is the source of truth, but callers that predate it (fixtures, ad-hoc
        scripts, the config API's `enabled` field) still write `enabled` alone. When the pair
        disagrees at save time, resolve toward whichever side the caller touched: `status`
        wins when `update_fields` names it without `enabled`, or on a create where a
        non-default status was passed explicitly; otherwise the `enabled` value is taken as
        the intent (True resumes any pause, False records a user pause).
        """
        update_fields = kwargs.get("update_fields")
        if self.enabled != (self.status in self.RUNNABLE_STATUSES):
            fields = set(update_fields) if update_fields is not None else None
            status_is_intent = (
                ("status" in fields and "enabled" not in fields)
                if fields is not None
                else (self._state.adding and self.status != self.Status.ACTIVE)
            )
            if status_is_intent:
                self.enabled = self.status in self.RUNNABLE_STATUSES
                touched = {"enabled"}
            else:
                self.status = self.Status.ACTIVE if self.enabled else self.Status.PAUSED_BY_USER
                self.pause_reason = None
                # An enabled-only write carries no actor, so the attribution stamp is cleared
                # rather than left pointing at whoever made the previous transition.
                self.status_changed_by = None
                touched = {"status", "pause_reason", "status_changed_by"}
                if not self._state.adding:
                    self.status_changed_at = timezone.now()
                    touched.add("status_changed_at")
            if fields is not None:
                kwargs["update_fields"] = fields | touched
        super().save(*args, **kwargs)

    @classmethod
    def _pause_reasons_share_writer(cls, current: str | None, incoming: "SignalScoutConfig.PauseReason") -> bool:
        """The ownership rule compares writers, not exact reasons: the inactivity sweep owns
        both `no_output` and `ignored`, and must be able to reclassify its own warning from
        one to the other without being refused as a foreign writer."""
        if current == incoming:
            return True
        inactivity: set[str] = set(cls.INACTIVITY_PAUSE_REASONS)
        return current in inactivity and incoming in inactivity

    def transition_status_by_system(
        self,
        new_status: "SignalScoutConfig.Status",
        *,
        pause_reason: "SignalScoutConfig.PauseReason",
        evaluated_at: datetime | None = None,
        max_enabled_scouts: int | None = None,
    ) -> bool:
        """Apply a system-driven status transition under the reason-scoped ownership rule.

        `pause_reason` names the calling writer (an inactivity sweep passes `no_output` or
        `ignored`, a failure breaker `repeated_failures`) as well as the reason recorded on a
        pause. The rule: a system writer may never touch `paused_by_user`, and may only move a
        scout whose current pause carries a reason it owns (`_pause_reasons_share_writer`), so
        independent pause mechanisms cannot clear or overwrite each other's state. The checks run against a freshly locked row,
        not the caller's instance, so a human pause or another writer's claim that landed
        after the caller read the row cannot be overwritten. Pass `evaluated_at` (when the
        caller read the state its decision is based on) to also refuse the transition if the
        status moved after that moment, e.g. a human re-enable racing a sweep's pause.
        `max_enabled_scouts` is the project's already-resolved enabled-scout ceiling, for a
        caller that is inside a locked section. Left `None`, a resume resolves it here — before
        the transaction opens, so the flag read never happens while row locks are held.
        Saves and returns True when the transition applies; returns False without writing
        when it is refused or a no-op.
        """
        if new_status == self.Status.PAUSED_BY_USER:
            raise ValueError("Only a user write may set paused_by_user.")
        # A resume must not carry the team past the enabled-scout cap: the pause freed a slot the
        # config API may have legitimately given to another scout since. Only a resume needs the
        # ceiling, so a pause pays for no flag read.
        resume_cap: int | None = None
        if new_status in self.RUNNABLE_STATUSES:
            from products.signals.backend.scout_harness.team_limits import (  # noqa: PLC0415 — importing via the scout_harness package init would put lazy_seed/skill_loader on the django.setup() path that loads this module
                max_enabled_scouts_for_team,
            )

            resume_cap = (
                max_enabled_scouts if max_enabled_scouts is not None else max_enabled_scouts_for_team(self.team_id)
            )
        with transaction.atomic():
            # One ordered query locks the whole team's rows, not just ours: the cap check below
            # counts sibling rows, so two concurrent resumes locking only their own rows would
            # each read the other as still paused and both slip under the cap. A single ordered
            # lock set also keeps concurrent transitions on one team deadlock-free. Team config
            # counts are small (capped) and transitions rare, so the wider lock is cheap.
            team_rows = {
                row.pk: row
                for row in type(self).all_teams.select_for_update().filter(team_id=self.team_id).order_by("pk")
            }
            locked = team_rows.get(self.pk)
            if locked is None:
                return False
            if locked.status == self.Status.PAUSED_BY_USER:
                return False
            if locked.status != self.Status.ACTIVE and not self._pause_reasons_share_writer(
                locked.pause_reason, pause_reason
            ):
                return False
            # A warning is weaker than a pause: a delayed or retried warn must not reopen a
            # scout its own writer already paused (pending_pause is runnable).
            if new_status == self.Status.PENDING_PAUSE and locked.status == self.Status.PAUSED_BY_SYSTEM:
                return False
            if (
                evaluated_at is not None
                and locked.status_changed_at is not None
                and locked.status_changed_at > evaluated_at
            ):
                return False
            if resume_cap is not None and locked.status not in self.RUNNABLE_STATUSES:
                peers = sum(1 for row in team_rows.values() if row.enabled and row.pk != locked.pk)
                if peers >= resume_cap:
                    return False
            recorded_reason = None if new_status == self.Status.ACTIVE else pause_reason
            if new_status == locked.status and recorded_reason == locked.pause_reason:
                return False
            locked.status = new_status
            locked.pause_reason = recorded_reason
            locked.status_changed_at = timezone.now()
            locked.status_changed_by = None
            locked.enabled = new_status in self.RUNNABLE_STATUSES
            update_fields = [
                "status",
                "pause_reason",
                "status_changed_at",
                "status_changed_by",
                "enabled",
                "updated_at",
            ]
            if new_status == self.Status.ACTIVE:
                # A resume always starts with a clean failure streak — otherwise the very next
                # failed run would re-trip the breaker off stale evidence.
                locked.consecutive_failure_count = 0
                update_fields.append("consecutive_failure_count")
            locked.save(update_fields=update_fields)
        for field in (
            "status",
            "pause_reason",
            "status_changed_at",
            "status_changed_by",
            "enabled",
            "consecutive_failure_count",
        ):
            setattr(self, field, getattr(locked, field))
        return True

    def in_cold_start_grace(self) -> bool:
        """True while the scout is provisional and system writers should not evaluate it.

        Anchored on `created_at`, re-anchored by any move back to `active`: a re-enable or a
        system resume grants a fresh window before the next evaluation. Deliberately not
        keyed on `status_changed_by` so the window survives the actor's account being
        deleted (`SET_NULL`). A `pending_pause` warning never re-anchors (status is not
        `active`), so a sweep cannot put its own candidates back into grace. Time-based
        only; a consumer that also wants a minimum-runs floor applies that on top, since the
        floor differs per writer.
        """
        anchor = self.created_at
        if self.status == self.Status.ACTIVE and self.status_changed_at is not None:
            anchor = max(anchor, self.status_changed_at)
        return timezone.now() < anchor + self.COLD_START_GRACE

    @property
    def tag_list(self) -> list[str]:
        """`tags` with the nullable column's NULL folded away, for readers.

        The API serializes this rather than the column so `tags` is a plain non-null list
        everywhere downstream. Serializing the column directly would surface `null` in the
        OpenAPI schema and, through the generated clients, force every consumer to tell "no
        tags" apart from "not set" — a distinction the column does not actually carry, since
        the AddField backfilled existing rows and every write path sends a list.
        """
        return self.tags or []

    def _get_before_update(self, **kwargs: Any) -> "SignalScoutConfig | None":
        # ModelActivityMixin's prior-state lookup goes through `objects` (the fail-closed
        # TeamScopedManager). Edits from Django admin / the coordinator / a shell run with no
        # team scope set, so route the lookup through the unscoped `all_teams` manager to avoid
        # a TeamScopeError when logging the change.
        if not self.pk:
            return None
        return type(self).all_teams.filter(pk=self.pk).first()


class SignalScoutRun(TeamScopedRootMixin, UUIDModel):
    """Bridge from a Tasks `TaskRun` to the scout skill that ran inside it.

    Mirrors `SignalReportTask` (the bridge used by the SignalReport research flow):
    a thin row that links a `tasks.TaskRun` to its scout-domain context. Status,
    timing, error, and chat-log live on the `TaskRun`; emitted findings are
    `Signal` / `SignalReport` rows created by `emit_signal`. This row carries only
    the scout-specific fields that need to be queryable as real columns
    (`skill_name` for the per-team running-check, `scout_config` for audit lineage,
    and the `emitted_count` / `emitted_finding_ids` emit tally so "did this run
    surface anything?" is a column lookup, not a prose-`summary` parse).
    """

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # 1:1 with the TaskRun the scout span ran inside. CASCADE: if the TaskRun is
    # purged (data retention), the scout-side bridge row goes with it.
    task_run = models.OneToOneField(
        "tasks.TaskRun",
        on_delete=models.CASCADE,
        related_name="signal_scout_run",
    )
    # Denormalised tenant boundary. Canonical via `task_run.task.team`, but kept
    # on this row so per-team queries (e.g. running-check) avoid the join and the
    # `TeamScopedRootMixin` fail-closed manager has a column to filter on.
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_scout_runs",
    )
    # SET_NULL so deleting a config row (e.g. recreating from scratch) doesn't
    # destroy the run history we want for audit and dedupe.
    scout_config = models.ForeignKey(
        SignalScoutConfig,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="runs",
    )
    skill_name = models.CharField(max_length=200)
    skill_version = models.IntegerField()
    # One-paragraph close-out the scout writes at end-of-run via `SignalScoutRunSummary`.
    # Searchable via ILIKE on the list endpoint — the dedupe path for runs that didn't
    # emit any findings (and so left no `Signal` row to query against). Empty default
    # so historical rows and mid-run reads return a string, not NULL.
    summary = models.TextField(blank=True, default="", db_default="")
    # Tally of findings this run actually emitted (preflight-skipped/dry-run emits don't
    # count). Bumped post-success by `emit_finding`; kept as a real column so a run that
    # surfaced something is queryable directly (the `emitted` filter on the list endpoint)
    # instead of parsing the prose `summary`. NOT an idempotency barrier — re-emitting the
    # same `finding_id` increments it again, just like it emits a second signal.
    # Nullable (with a 0 `db_default`) so the AddField stays non-blocking on a table that
    # already has rows — new and historical rows both read 0; NULL is permitted but never
    # written by the ORM path.
    emitted_count = models.IntegerField(null=True, default=0, db_default=0)
    # The `finding_id`s behind `emitted_count`, in emit order — lets a caller tie a run back
    # to its `Signal` rows (`source_id = run:<run_id>:finding:<finding_id>`) without a
    # ClickHouse scan. Parallel to `emitted_count` (`len(emitted_finding_ids) == emitted_count`).
    emitted_finding_ids = models.JSONField(null=True, blank=True, default=list, db_default=[])
    # The `SignalReport` ids a run authored directly via `emit_report` (the second emit channel),
    # in emit order. Parallel to `emitted_finding_ids` but for the report-authoring path: a scout
    # that opts into `emit_report` writes a full report rather than a weak signal, so its output
    # isn't a `finding_id` -> signal but a `report_id` the run owns. Lets "which reports did this
    # run create/edit?" be a column lookup. Nullable with a `[]` db_default so the AddField stays
    # non-blocking on the populated table — new and historical rows both read `[]`.
    emitted_report_ids = models.JSONField(null=True, blank=True, default=list, db_default=[])
    # The `SignalReport` ids a run *mutated* via `edit_report` (rewrote title/summary and/or appended a
    # note) — the edit-channel counterpart to `emitted_report_ids`. Deduped (set-membership, not a
    # multiset): a run that edits the same report twice records it once, because the queryable question
    # is "which reports did this run touch?", not "how many edits did it make" — that detail lives in the
    # per-report artefact log. Distinct from `emitted_report_ids` because `edit_report` targets ANY inbox
    # report (pipeline-authored included), so an edited id is generally NOT one the run authored. Nullable
    # with a `[]` db_default so the AddField stays non-blocking on the populated table.
    edited_report_ids = models.JSONField(null=True, blank=True, default=list, db_default=[])
    # Scout-owned per-run context — the native home for run dimensions that matter operationally
    # but don't each warrant a dedicated column. Two regions, distinguished by who writes them.
    # Top-level keys are stamped write-once by the runner at run creation, and split by whether
    # they are always present. `harness_prompt_version` / `report_channel` / `skill_origin` always
    # are: they pin down which instructions the run was given, and each is unrecoverable later
    # (the prompt has no version history, `allowed_tools` can be edited, and a seeded row flips to
    # `custom` the moment a team edits it), which is what makes them worth stamping rather than
    # resolving at read time. `model` / `runtime_adapter` / `reasoning_effort` appear only when the
    # `scouts-model-selection` gate or a runtime pin overrode the agent-server default, so their
    # absence is meaningful. New runner-known dimensions belong there, stamped by `_create_run_row`.
    # The nested `derived` object is written once at finalize by
    # `scout_harness/derived_metadata.py` and holds booleans the harness computes from the run's
    # own output, so "what kind of run was this?" is a field lookup rather than prose parsing.
    # Both regions are server-written: nothing here is scout-authored, which is what makes the
    # column safe to query directly. `run_note` is the exception to "resolved by the harness": it is
    # the note a person typed when triggering the run by hand, so read it as prose, not a dimension.
    # Nullable with a `{}` db_default so the AddField stays non-blocking on the populated table.
    metadata = models.JSONField(null=True, blank=True, default=dict, db_default={})
    total_spend = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True)
    # Keep private trial documents separate from metadata inspected by ordinary scout history queries.
    trial_state = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Last touch on the row. The `summary`, the emit and edit tallies, and `metadata` all land after
    # the row is created, so a reader keyed on `created_at` alone never sees a settled run. Nullable
    # with no backfill so the AddField stays non-blocking on the populated table: the rows the column
    # never observed read NULL, and a reader that wants one timestamp per row takes
    # `coalesce(updated_at, created_at)`.
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        verbose_name = "Signal scout run"
        verbose_name_plural = "Signal scout runs"
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["team", "skill_name"], name="signal_scout_run_skill_idx"),
            # The per-scout run window ("last N runs of each scout") probes one scout at a time,
            # constraining all three keys, so each probe reads only the entries it returns. The
            # index above stops at the partition key, which leaves the planner sorting every one of
            # a scout's runs to take the newest N — on a table that only ever grows, and a read the
            # inbox repeats every 60 seconds.
            models.Index(
                fields=["team", "skill_name", "-created_at"],
                name="signal_scout_run_recent_idx",
            ),
            # The team-wide run search and the fleet summary filter on team only, with no scout key, so
            # the index above cannot serve their newest-first order and the planner sorts every one of
            # the team's runs before it applies the limit.
            models.Index(fields=["team", "-created_at"], name="signal_scout_run_team_new_idx"),
            # "which run authored this report?" is a jsonb containment lookup (`@>`) that
            # `dismissal_notes` runs on the dismissal request path, batched into one OR'd query per
            # request. Without these the planner can only seq-scan the team's runs, and this table
            # grows about one row per scout per run interval with no pruning, so the scan would get
            # slower for the life of the project.
            GinIndex(fields=["emitted_report_ids"], name="signal_scout_run_emitted_idx"),
            GinIndex(fields=["edited_report_ids"], name="signal_scout_run_edited_idx"),
            models.Index(
                models.F("team"),
                MD5(KeyTextTransform("run_note", "metadata")),
                condition=models.Q(metadata__triggered_by="monitoring"),
                name="signal_scout_monitor_note_idx",
            ),
        ]

    def save(self, *args: Any, update_fields: Any = None, **kwargs: Any) -> None:
        # `auto_now` only fires for the fields a narrowed write names, and every post-create writer
        # on this row narrows. Widening here rather than at each call site keeps a new writer honest.
        if update_fields is not None:
            update_fields = [*update_fields, "updated_at"]
        super().save(*args, update_fields=update_fields, **kwargs)


class SignalScoutEmission(TeamScopedRootMixin, UUIDModel):
    """One persisted row per finding a scout run emitted to the inbox.

    The durable, queryable record of *what* a scout surfaced — written at emit time by
    `emit_finding`, in the same transaction as the run's `emitted_count` tally bump. It lets a
    team (and its MCP agents) read a run's findings directly via API/MCP without scanning the
    ClickHouse signal store or parsing `source_id`. It complements, not replaces, that store:
    ClickHouse is keyed for embedding/grouping, lags emit by the fire-and-forget Temporal
    pipeline, and can drop under buffer backpressure — this row reflects the emit
    deterministically at the moment it fired.

    Parallel to `SignalScoutRun.emitted_finding_ids` (one row per emit, in emit order) and, like
    that tally, NOT an idempotency barrier: re-emitting the same `finding_id` writes a second
    row, mirroring the second signal it produces downstream.
    """

    # See SignalScoutConfig.all_teams for rationale: emit can run with no team scope set
    # (Temporal activity), so the write path needs the unscoped manager.
    all_teams = models.Manager()  # noqa: DJ012

    # Denormalised tenant boundary, matching `SignalScoutRun`. Canonical via `scout_run.team`,
    # kept on this row so the `TeamScopedRootMixin` fail-closed manager has a column to filter on.
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_scout_emissions",
    )
    # CASCADE: an emission is meaningless without its run; purging the run (or the TaskRun it
    # bridges, via that row's own CASCADE) takes the per-finding rows with it.
    scout_run = models.ForeignKey(
        SignalScoutRun,
        on_delete=models.CASCADE,
        related_name="emissions",
    )
    # Stable finding id the agent emitted under — baked into `source_id` below and present in the
    # run's `emitted_finding_ids`.
    finding_id = models.CharField(max_length=200)
    # The emitted signal's `description` (the finding prose surfaced to the inbox). Bounded
    # upstream by `MAX_FINDING_DESCRIPTION_LENGTH` on the emit serializer and the emit_signal
    # token cap, so it stays well clear of row-size concerns.
    description = models.TextField()
    severity = models.CharField(max_length=20, null=True, blank=True)
    # Slug tags the scout attached to the finding (normalized lowercase kebab-case, capped at
    # emit). This row is what feeds the per-scout tag-vocabulary feedback loop in the run prompt
    # (`recent_tag_usage`), so the vocabulary derives from emitted behavior, not a maintained list.
    tags = models.JSONField(default=list, blank=True)
    # Deterministic `run:<run_id>:finding:<finding_id>` — the join key back into the signal store
    # for the full embedding/grouping view of this finding.
    source_id = models.CharField(max_length=200)
    emitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Signal scout emission"
        verbose_name_plural = "Signal scout emissions"
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["team", "scout_run"], name="signal_scout_emission_run_idx"),
        ]


class SignalScoutMessage(TeamScopedRootMixin, UUIDModel):
    """One message a scout run asked to send to a person or channel through an owner-set route.

    Written by the `scout-send-message` tool (`scout_harness/tools/messages.py`) as `queued` and sent
    when the run ends, so a report the run edits several times reaches Slack once. A second call in
    the same run with the same route and `dedupe_key` replaces the queued row, which the unique
    constraint on `(run, route_key, dedupe_key)` enforces. The rows that reach `sent` are what the
    per-scout cap and the 30-day dedupe window read.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        # A dry run (`emit=False`) records what it would have sent and posts nothing.
        DRY_RUN = "dry_run", "Dry run"
        # Queued, then not sent at the end of the run: see `drop_reason`.
        DROPPED = "dropped", "Dropped"

    class DropReason(models.TextChoices):
        FLAG_OFF = "flag_off", "Feature off"
        # The owner turned `emit` off after the message was queued.
        EMIT_OFF = "emit_off", "Emit off"
        ROUTE_REMOVED = "route_removed", "Route removed"
        REPORT_MISSING = "report_missing", "Report missing"
        # The report is suppressed by the safety judge, deleted, or failed, so the inbox does not show it.
        REPORT_HIDDEN = "report_hidden", "Report hidden"
        NO_SLACK_INTEGRATION = "no_slack_integration", "No Slack integration"
        # Another run sent the same route and key after this message was queued.
        DUPLICATE = "duplicate", "Duplicate"
        # Left queued by a failed send for longer than the cap window, so no longer worth sending.
        EXPIRED = "expired", "Expired"
        # The scout's cap, read again at send time, was already spent: lowered mid-run, or filled by an overlapping run.
        OVER_CAP = "over_cap", "Over cap"

    # See SignalScoutConfig.all_teams for rationale: the end-of-run send runs with no team scope set.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    run = models.ForeignKey(SignalScoutRun, on_delete=models.CASCADE, related_name="messages")
    # The scout is the lane, not the config row, as for the run guard: configs are SET_NULL on runs,
    # so a config recreated mid-window must not reset the cap or the dedupe window.
    skill_name = models.CharField(max_length=200)
    # Null only on a dry run, which writes no report. The tool requires it on every other run.
    report = models.ForeignKey(SignalReport, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    route_key = models.CharField(max_length=64)
    dedupe_key = models.CharField(max_length=200)
    title = models.CharField(max_length=200)
    body = models.TextField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    drop_reason = models.CharField(max_length=32, choices=DropReason.choices, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Signal scout message"
        verbose_name_plural = "Signal scout messages"
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(
                fields=["run", "route_key", "dedupe_key"], name="signal_scout_message_run_key_uniq"
            ),
        ]
        indexes = [
            models.Index(fields=["team", "skill_name", "status", "sent_at"], name="signal_scout_message_lane_idx"),
        ]


class SignalScoutMessageDelivery(TeamScopedRootMixin, UUIDModel):
    """One Slack recipient of a sent `SignalScoutMessage`, with the outcome of its delivery task.

    A message whose route names two targets that resolve to the same Slack id gets one row, and so
    one post. The Celery delivery task reads the row by id and writes `status`, `slack_ts` and
    `error_code` back, so a retry of the task cannot post a second time once one post landed.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    class TargetType(models.TextChoices):
        SLACK_DM = "slack_dm", "Slack direct message"
        SLACK_CHANNEL = "slack_channel", "Slack channel"

    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    message = models.ForeignKey(SignalScoutMessage, on_delete=models.CASCADE, related_name="deliveries")
    target_type = models.CharField(max_length=16, choices=TargetType.choices)
    # The Slack member or channel id, without the picker's `|name` suffix.
    target_id = models.CharField(max_length=64)
    integration_id = models.IntegerField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    slack_ts = models.CharField(max_length=64, null=True, blank=True)
    error_code = models.CharField(max_length=64, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal scout message delivery"
        verbose_name_plural = "Signal scout message deliveries"
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["message", "target_id"], name="signal_scout_msg_delivery_uniq"),
        ]
        indexes = [
            # The FK's own index is off; team deletion and the pending-delivery recovery read by team.
            models.Index(fields=["team", "status", "created_at"], name="signal_scout_msg_dlv_team_idx"),
        ]


class SignalScoutPendingTrigger(TeamScopedRootMixin, UUIDModel):
    """A workflow "Run scout" fire that arrived while its scout was busy, waiting for a run.

    Written when the workflow cooldown or the in-flight gate turns a fire away, and deleted when a
    run takes it: the coordinator attaches it to a due scheduled run, or dispatches one
    workflow-triggered run carrying every pending fire of the lane. See
    `scout_harness/workflow_trigger_queue.py`. Rows exist only while a fire waits, so the table
    stays small and the coordinator can read all of it each tick.
    """

    # See SignalScoutConfig.all_teams for rationale: the coordinator drains with no team scope set.
    all_teams = models.Manager()  # noqa: DJ012

    # No single-column index: the lane index below leads with team_id.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    skill_name = models.CharField(max_length=200)
    # The note the step rendered from its triggering event. Blank means the event fired with no note.
    note = models.TextField(blank=True, default="")
    # The HogFlow whose step fired. Not a foreign key: workflows belong to another product.
    workflow_id = models.CharField(max_length=64, null=True, blank=True)
    received_at = models.DateTimeField()

    class Meta:
        verbose_name = "Signal scout pending trigger"
        verbose_name_plural = "Signal scout pending triggers"
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["team", "skill_name", "received_at"], name="signal_scout_pending_lane_idx"),
        ]


class SignalScratchpad(TeamScopedRootMixin, UUIDModel):
    """Narrow per-team memory surface for the Signals scout fleet — MCP-readable across agents.

    Scratchpad entries are keyed prose notes the scout fleet writes during runs and
    reads back on future runs (intra-fleet memory) — classifications, dedupe
    fingerprints, learned team quirks the scout decided not to re-emit. The MCP
    read surface is intentional product design: any agent (PostHog AI, ad-hoc
    investigators, other scouts) can read what the scout fleet has learned about
    a team.

    Distinct in shape from PostHog AI's memory primitives (`CoreMemory`,
    `AgentMemory`) — those are singleton-per-team blob or per-conversation
    embedded snippets, neither of which fits the scout's per-key cross-agent
    read pattern. Kept narrow to the scouts feature on purpose; not a shared
    primitive.

    Most entries are durable, so `expires_at` is nullable and unset by default. It
    exists for the memories that are true only for a while — a cooldown, a window to
    watch — which a scout would otherwise have to come back and `forget` by hand.
    Expiry first hides a row from `search_scratchpad`: the key stays taken (so the
    upsert keeps working) and a human auditing the fleet's memory can still read it
    back with `include_expired`. Then, once its expiry is more than
    `SCRATCHPAD_EXPIRY_GRACE_DAYS` in the past, the daily
    `prune_expired_scratchpad_entries` janitor hard-deletes the row, so a lapsed
    memory cannot pile up forever. A durable entry (`expires_at` NULL) is never
    swept.

    A `remember` that changes an entry's `content` or `expires_at`, and a `forget`, first
    copy the previous state to `SignalScratchpadRevision`, so a bad write can be read back
    and restored with a plain `remember`. The entry row itself keeps only its current state.
    """

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_scratchpads",
    )
    # Semantic key, scout-chosen. Unique per team.
    key = models.CharField(max_length=300)
    # Prose for prompt injection — the scout reads this verbatim.
    content = models.TextField()
    # The run that wrote this entry. SET_NULL so deleting a run row doesn't
    # destroy the memory it left behind.
    created_by_run = models.ForeignKey(
        SignalScoutRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scratchpads_created",
    )
    # Who wrote the entry when `created_by_run` cannot say. A scout run names its skill through
    # the FK; a report-pipeline stage has no `SignalScoutRun` row, so it stamps a `pipeline:*`
    # identity here instead (see `scout_harness/note_targets.py`). Written on create only, so an
    # upsert by a later writer keeps the original creator — same rule as `created_by_run`.
    created_by_identity = models.CharField(max_length=64, null=True, blank=True)
    # Null = durable (the default). Set to drop the entry out of scout searches once
    # its shelf life is up. Mirrors `SignalScoutNote.expires_at`.
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal scratchpad"
        verbose_name_plural = "Signal scratchpads"
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["team", "key"], name="signal_scratchpad_unique_team_key"),
        ]
        indexes = [
            models.Index(fields=["team", "-updated_at", "-id"], name="signal_scratchpad_team_upd_idx"),
            # The unique `(team, key)` index cannot serve a `key` prefix LIKE under a non-C collation.
            models.Index(
                fields=["team", "key"],
                name="signal_scratchpad_key_like_idx",
                opclasses=["int4_ops", "varchar_pattern_ops"],
            ),
            # Back the `text` search. On UPPER(...) because icontains compiles to
            # UPPER(col::text) LIKE UPPER(pattern) on Postgres. Direct updates avoid pending-list
            # merges that make one insert absorb the batched GIN maintenance of earlier writes.
            GinIndex(
                OpClass(Upper("content"), name="gin_trgm_ops"),
                name="signal_scratchpad_content_trgm",
                fastupdate=False,
            ),
            GinIndex(
                OpClass(Upper("key"), name="gin_trgm_ops"),
                name="signal_scratchpad_key_trgm",
                fastupdate=False,
            ),
        ]


class SignalScratchpadRevision(TeamScopedRootMixin, UUIDModel):
    """The state a `SignalScratchpad` entry held before a write replaced or deleted it.

    Written in the transaction that locks the entry, and only when the write changes
    `content` or `expires_at`, so an identical rewrite stores nothing. Keyed on the entry's
    `(team, key)` rather than a foreign key, because a `forget` deletes the entry and its
    revisions stay readable by that key. The daily `prune_expired_scratchpad_entries` janitor
    removes revisions older than `SCRATCHPAD_REVISION_RETENTION_DAYS` and any past
    `SCRATCHPAD_REVISIONS_PER_KEY` for one key. A separate table leaves the hot entry row and
    its search indexes alone. Private trial memory never reaches it.
    """

    class Change(models.TextChoices):
        OVERWRITE = "overwrite"
        FORGET = "forget"

    # See SignalScoutConfig.all_teams for rationale: the janitor sweeps with no team scope set.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    key = models.CharField(max_length=300)
    content = models.TextField()
    expires_at = models.DateTimeField(null=True, blank=True)
    change = models.CharField(max_length=16, choices=Change.choices)
    changed_at = models.DateTimeField(auto_now_add=True)
    # Who made the change: the scout run its sandbox token is bound to, or the `pipeline:*`
    # identity of a report-pipeline stage. Editor discard does not create a revision.
    changed_by_run = models.ForeignKey(
        SignalScoutRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    changed_by_identity = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        verbose_name = "Signal scratchpad revision"
        verbose_name_plural = "Signal scratchpad revisions"
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["team", "key", "-changed_at"], name="signal_scratchpad_rev_key_idx"),
            models.Index(fields=["changed_at"], name="signal_scratchpad_rev_at_idx"),
        ]


class SignalScoutNote(TeamScopedRootMixin, UUIDModel):
    """Steering notes humans (or other agents) leave for the scout fleet — read at run time.

    The inbound complement to `SignalScratchpad`: scratchpad is what the fleet *learned*
    (agent-authored, sandbox-write-only); a note is what the team wants the fleet to *know*
    (authored via the user-grantable `signal_scout:write` scope). Notes are the lightweight
    steering channel for feedback and pointers that don't warrant editing a scout's skill
    body — "look into X", "stop flagging Y", "we shipped Z on Tuesday". A note targets one
    scout (`skill_name`) or the whole fleet (blank `skill_name`); each run lists the notes
    addressed to it as prior context and weighs them like any other input. A stage of the
    report pipeline can be addressed too, through a reserved `pipeline:*` audience that rides
    the same column (see `PIPELINE_AUDIENCES` in `scout_harness/note_targets.py`); no scout ever
    reads one, because the run-time list matches `skill_name` exactly.

    Trust model: scouts read note content verbatim while holding privileged sandbox tools,
    so writing a note is gated to skill-authoring-level authorization — API keys need
    `llm_skill:write` on top of `signal_scout:write`, and every writer must clear the
    `llm_skill` RBAC editor bar (see `SignalScoutNoteViewSet`). A caller who can leave a
    note could therefore already steer the fleet by editing its skills; notes add a cheaper
    channel, not new power. The run prompt additionally frames note content as advisory
    steering that never overrides the harness ground rules.

    Four more writers derive rows from inbox activity, each re-checking the RBAC leg of this gate
    themselves (the actions behind them need only `task:write`) against the canonical project whose
    scouts read the row. They differ on the key-scope leg, because they differ on whether this note is
    the only way the text reaches a scout:
    - `REPORT_DISMISSAL` — judging a report with a note (dismiss, snooze, or restore; not resolve),
      see `dismissal_notes.py`. Its text also lands on the `dismissal_note` field of the reports API,
      which every scout is told to read, so the note opens no channel a `task:write` caller lacks and
      the key scopes aren't required on top.
    - `REPORT_DISCUSSION` — opening a discussion on a report with a question, see
      `discussion_notes.py`. The question otherwise lives only on the ephemeral discussion task, which
      is in no scout's run context, so this note is its sole carrier and the full gate applies —
      `llm_skill:write` and `signal_scout:write` included.
    - `REPORT_FEEDBACK` — rating a report useful/not useful with a note, see `feedback_notes.py`. Like
      a discussion the note is the only path the text takes to a scout (the rating otherwise lands only
      on a product-analytics event), so the full gate applies too. Forwarded only for a report with a
      resolvable authoring scout, since the feedback is a verdict on that scout's own report.
    - `REPORT_REVIEWER_CORRECTION` — adding or removing a suggested reviewer on a report, see
      `reviewer_correction_notes.py`. Like a dismissal the logins it names already reach scouts by
      another path (the report's reviewers artefact, and the project profile's recent corrections), so
      the key scopes aren't required on top. It is the only derived kind addressed to more than the
      authoring scout: a removed login is also sent to every scout whose `reviewer:` memory names it,
      because those are the scouts still routing on it. A claim by a person or their agent uses the
      same kind as positive evidence, and reaches the holders of the claimant's memory the same way.
    `origin` keeps the kinds apart so the run prompt can frame a dismissal as one reviewer's verdict
    on one report, a discussion as a question to weigh, feedback as a reader's rating, and a reviewer
    correction as a trigger to revisit routing memory — rather than fleet-level steering.
    """

    class Origin(models.TextChoices):
        HUMAN = "human", "Left directly"
        REPORT_DISMISSAL = "report_dismissal", "Derived from inbox dismissal feedback"
        REPORT_DISCUSSION = "report_discussion", "Derived from inbox discussion feedback"
        REPORT_FEEDBACK = "report_feedback", "Derived from inbox report feedback"
        REPORT_REVIEWER_CORRECTION = "report_reviewer_correction", "Derived from an inbox reviewer correction"
        REPORT_NOTE = "report_note", "Left from an inbox report"

    @classmethod
    def derived_origins(cls) -> tuple[str, ...]:
        """Every origin but `HUMAN`: the rows derived from inbox activity, which quote report content.

        Readers that withhold derived rows — the notes list gate, and the implementation-run steering
        loader — read this rather than listing the kinds, so a new origin is withheld from the moment
        it exists. Naming the kinds instead leaves a deploy window where a reader that predates the
        newest one hands it to a caller who may not read reports.
        """
        return tuple(origin for origin in cls.Origin.values if origin != cls.Origin.HUMAN)

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating
    # this table takes no lock on those parents (app-level enforcement only).
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="signal_scout_notes",
    )
    # Who the note is addressed to: a configured scout's skill name, a reserved
    # pipeline audience (`pipeline:*`), or blank for the whole fleet. A blank target is seen by
    # every reader alongside its own targeted notes.
    skill_name = models.CharField(max_length=200, blank=True, default="", db_default="")
    # Prose the scout reads verbatim. Bounded by the create serializer, not the column.
    content = models.TextField()
    # Who left the note. SET_NULL so removing a user keeps the note (its content still steers).
    created_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
    )
    # Optional TTL — expired notes drop out of the default list view, so time-boxed steering
    # ("watch checkout closely this week") retires itself without a delete.
    expires_at = models.DateTimeField(null=True, blank=True)
    # How the row got here, surfaced to the run so a scout can weigh a reviewer's verdict on one
    # report differently from a skill author's fleet steering (see the trust model above). Carries
    # a `db_default` because the nodejs/rust test schema is built straight from model definitions
    # with migrations disabled, where a Python-only `default` is invisible.
    origin = models.CharField(max_length=32, choices=Origin, default=Origin.HUMAN, db_default=Origin.HUMAN)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Signal scout note"
        verbose_name_plural = "Signal scout notes"
        default_manager_name = "all_teams"
        indexes = [
            # The run-time read is "recent notes for this team (optionally one skill)" — newest first.
            models.Index(fields=["team", "-created_at"], name="signal_scout_note_recent_idx"),
        ]


class SignalProjectProfile(TeamScopedRootMixin, UUIDModel):
    """Deterministic snapshot of "what's true about this project" — agent orientation surface.

    One row per (team, computed_at). The payload holds the inventory layer only. The last
    few rows per team are kept for debugging.

    Profile is the *deterministic ground truth* about a project (computed from authoritative
    tables). Distinct from `SignalScratchpad`, which is the *agent's inferred learnings* (possibly
    wrong, TTL'd). Profile feeds memory; memory does not update profile.
    """

    # See `SignalScoutConfig.all_teams` for the rationale on the unscoped sibling manager
    # and `default_manager_name`.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_project_profiles",
    )
    computed_at = models.DateTimeField(auto_now_add=True)
    # Soft TTL (`PROFILE_TTL`) — `get_project_profile` treats rows past expiry as cache misses
    # and recomputes for the scout. Read-only callers still get an expired row, marked stale. Callers that know the underlying data
    # just changed can punch through the cache via `get_project_profile(force_refresh=True)`.
    expires_at = models.DateTimeField()
    # Bumps when the inventory schema changes meaningfully so `get_project_profile` can
    # invalidate stale rows without a manual backfill.
    source_version = models.CharField(max_length=40)
    # Structured payload: `{inventory: {...}}`. Stored as jsonb because the payload is written by one
    # builder, read whole, and never field-queried — relational columns would buy no query
    # benefit and a migration per section as coverage grows. Not schemaless, though:
    # `build_inventory` returns a validated `Inventory` model (see
    # `scout_harness/profile/schema.py`), so the jsonb is schema-backed on write.
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Signal project profile"
        verbose_name_plural = "Signal project profiles"
        default_manager_name = "all_teams"
        indexes = [
            # `get_project_profile` reads the newest non-expired row for a team — supports the
            # ORDER BY computed_at DESC LIMIT 1 lookup pattern.
            models.Index(fields=["team", "-computed_at"], name="signal_proj_profile_recent_idx"),
        ]


class SignalRepositoryAreaActivity(TeamScopedRootMixin, UUIDModel):
    """Cached recent-contributor map for one (repository, area) pair.

    Backs recency-aware reviewer suggestion (`report_generation/repo_activity.py`). An
    *area* is a path prefix (see `area_for_path`); `""` means the repository root. Rows are
    created on demand, refreshed lazily when stale, and kept warm by the weekly
    `refresh_signal_repository_activity` task — which only re-fetches rows read recently
    (`last_used_at`), so abandoned areas age out of the warm set.
    """

    # db_constraint=False: creating an FK constraint locks the hot posthog_team table and
    # has blocked deploys — app-level enforcement only (same as SignalReportRefund).
    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="signal_repo_area_activities",
        db_constraint=False,
    )
    # Normalized "owner/repo", lowercase.
    repository = models.CharField(max_length=400)
    area = models.CharField(max_length=400, blank=True)
    # [{login, name, commit_count, last_commit_at, last_commit_sha, last_commit_url}]
    contributors = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Null until the first successful GitHub fetch.
    refreshed_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Signal repository area activity"
        verbose_name_plural = "Signal repository area activities"
        constraints = [
            models.UniqueConstraint(fields=["team", "repository", "area"], name="signal_repo_area_activity_uniq"),
        ]


class SignalScoutSuggestionSet(TeamScopedRootMixin, UUIDModel):
    """The pre-computed "Suggested for this project" scout batch, one row per team.

    The push-side complement to the "Suggest a scout" chat button: a headless task scans the
    project ahead of time (`scout_harness/suggestions.py`, dispatched by the
    `SuggestScoutsCoordinatorWorkflow`) and writes 3-5 suggestions here, so the scouts tab can
    offer them with zero wait. The row doubles as the planner's per-team state: `last_requested_at`
    is what "overdue" is measured from, `consecutive_failures` feeds the per-team breaker, and a
    team with no row has never been generated for.

    Items live in one JSON column rather than a child table because the only reads are "the
    whole batch for this team" and per-item writes are two flags (`dismissed_at`,
    `created_config_id`). Cross-team analysis rides the product events the surface emits, not
    SQL over the JSON. Exploding into rows is a mechanical upgrade if per-item history across
    refreshes is ever wanted.
    """

    class Status(models.TextChoices):
        # A batch exists and describes the fleet as it is now. Age is `generated_at`; the
        # scheduled refresh, not the status, is what bounds it.
        FRESH = "fresh", "Fresh"
        # A batch exists but the fleet changed since it was generated.
        STALE = "stale", "Stale"
        # The last generation attempt did not produce a batch; the prior items (if any) remain.
        FAILED = "failed", "Failed"
        # The last generation completed and found nothing worth suggesting.
        EMPTY = "empty", "Empty"
        # The project was too quiet in the activity window to be worth a scan, so none ran.
        LOW_ACTIVITY = "low_activity", "Low activity"

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # db_constraint=False: creating an FK constraint locks the hot posthog_team table and has
    # blocked deploys (same as SignalScoutNote); app-level enforcement only.
    team = models.OneToOneField(
        "posthog.Team",
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="+",
    )
    # The suggestion records (`ScoutSuggestionItem` shape plus per-item `dismissed_at`,
    # `dismissed_by_id`, `created_config_id`). Empty until the first successful generation.
    items = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=16, choices=Status, default=Status.EMPTY, db_default=Status.EMPTY)
    # Batch provenance. `fleet_snapshot` is the enabled skill names at generation time so a later
    # reader can tell a suggestion went stale because the fleet changed, not because time passed.
    generated_at = models.DateTimeField(null=True, blank=True)
    task_run_id = models.UUIDField(null=True, blank=True)
    model = models.CharField(max_length=200, blank=True, default="", db_default="")
    fleet_snapshot = models.JSONField(default=list, blank=True)
    # Planner state. `last_requested_at` advances when a child workflow is dispatched (not when it
    # finishes) so a stuck or failed child does not get re-dispatched every tick.
    last_requested_at = models.DateTimeField(null=True, blank=True)
    last_completed_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField(default=0, db_default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Signal scout suggestion set"
        verbose_name_plural = "Signal scout suggestion sets"
        default_manager_name = "all_teams"


class SignalScoutBackgroundBand(TeamScopedRootMixin, UUIDModel):
    """The activity band of one project that can get a background scout, one row per team.

    A nightly job (`scout_harness/background_bands.py`) writes the full set and deletes every row
    for a project that is no longer eligible. Each background lane samples a percentage of each band
    from the rows of its own `audience` (see `team_limits.parse_background_lanes`).
    """

    class Audience(models.TextChoices):
        """The background lanes that can sample the project. A project is in exactly one audience."""

        NOT_SET_UP = "not_set_up", "Not set up"
        SET_UP = "set_up", "Set up"

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # db_constraint=False: creating an FK constraint locks the hot posthog_team table and has
    # blocked deploys (same as SignalScoutSuggestionSet); app-level enforcement only.
    team = models.OneToOneField(
        "posthog.Team",
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="+",
    )
    band = models.PositiveSmallIntegerField()
    # `db_default` alongside `default` keeps the AddField non-blocking and fills the existing rows,
    # which the nightly job wrote for projects that did not set Signals up.
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        default=Audience.NOT_SET_UP,
        db_default=Audience.NOT_SET_UP,
    )
    computed_at = models.DateTimeField()

    class Meta:
        verbose_name = "Signal scout background band"
        verbose_name_plural = "Signal scout background bands"
        default_manager_name = "all_teams"


class SignalSpend(TeamScopedRootMixin, UUIDModel):
    """Deliberately transient receipts for monthly billing and cost displays.

    Rows expire three calendar months after creation, including failed and unsettled spend.
    Consumers must tolerate expiry rather than depend on lifetime accounting or deduplication.
    """

    class Kind(models.TextChoices):
        RESEARCH = "research"
        REPO_SELECTION = "repo_selection"
        CUSTOM_AGENT = "custom_agent"
        AD_HOC = "ad-hoc"
        SCOUT_RUN = "scout_run"
        REVIEWER_TRIGGERED_IMPLEMENTATION = "reviewer_triggered_implementation"
        SCOUT_TRIGGERED_IMPLEMENTATION = "scout_triggered_implementation"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # Old workers omit kind during rolling deploys; their receipts remain unbillable.
    kind = models.CharField(max_length=40, choices=Kind.choices, null=True)
    signal_id = models.UUIDField(null=True, blank=True)
    scout_run = models.ForeignKey(
        SignalScoutRun, on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name="+"
    )
    # Only implementation spend is report-owned; signals and scout runs drive all other spend.
    report = models.ForeignKey(
        SignalReport, on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name="+"
    )
    task_run_id = models.UUIDField(null=True, blank=True, unique=True)
    trial_grant = models.ForeignKey(
        "signals.SignalTrialGrant",
        on_delete=models.PROTECT,
        db_constraint=False,
        db_index=False,
        null=True,
        blank=True,
        related_name="+",
    )
    pending_requests = models.JSONField(default=dict, db_default={})
    finalization_requested_at = models.DateTimeField(null=True, blank=True)
    llm_failed_stages = ArrayField(models.CharField(max_length=100), default=list, db_default=[])
    spend = models.DecimalField(
        max_digits=20, decimal_places=4, default=0, db_default=0, help_text="Customer spend in USD cents"
    )
    accounting_failed = models.BooleanField(default=False)
    accounting_pending = models.BooleanField(default=False, db_default=False)
    finalized_at = models.DateTimeField(null=True, blank=True, db_index=True)
    billing_exempt = models.BooleanField(default=False, db_default=False)
    # Freeze the meter at admission: a later plan change must not bill the same work twice.
    # Existing receipts and old workers retain the legacy PR meter.
    usage_billing = models.BooleanField(default=False, db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["team", "signal_id"], name="signals_spend_signal_idx"),
            models.Index(fields=["created_at"], name="signals_spend_created_at_idx"),
            models.Index(fields=["trial_grant"], name="signals_spend_trial_grant_idx"),
            models.Index(
                fields=["updated_at"],
                condition=models.Q(accounting_pending=True, accounting_failed=False),
                name="signals_spend_pending",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "signal_id"], condition=models.Q(kind="ad-hoc"), name="signals_owner_spend_ad_hoc"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind__isnull=False)
                    & (
                        models.Q(signal_id__isnull=False, scout_run__isnull=True, report__isnull=True)
                        & (
                            models.Q(kind="ad-hoc", task_run_id__isnull=True)
                            | models.Q(kind__in=["research", "repo_selection"], task_run_id__isnull=False)
                        )
                        | models.Q(
                            kind="custom_agent",
                            task_run_id__isnull=False,
                            signal_id__isnull=True,
                            scout_run__isnull=True,
                            report__isnull=True,
                        )
                        | models.Q(
                            kind="scout_run",
                            scout_run__isnull=False,
                            signal_id__isnull=True,
                            report__isnull=True,
                            task_run_id__isnull=False,
                        )
                        | models.Q(
                            kind__in=["reviewer_triggered_implementation", "scout_triggered_implementation"],
                            report__isnull=False,
                            signal_id__isnull=True,
                            scout_run__isnull=True,
                            task_run_id__isnull=False,
                        )
                    )
                    | models.Q(
                        kind__isnull=True,
                        task_run_id__isnull=True,
                        report__isnull=True,
                        finalized_at__isnull=True,
                        spend=0,
                    )
                ),
                name="signals_owner_spend_kind_owner_v2",
            ),
            models.CheckConstraint(condition=models.Q(spend__gte=0), name="signals_owner_spend_nonnegative"),
        ]


class UserActivitySummary(TeamScopedRootMixin, UUIDModel):
    """One rolling LLM summary of what one user has been doing in one project.

    `update_activity_summary` in `activity_summary/logic.py` writes it from the user's own tasks and
    activity log rows. A failed update records the error and keeps the last good summary and the
    watermark, so the next update reads the same inputs again.
    """

    class Status(models.TextChoices):
        OK = "ok"
        FAILED = "failed"
        # No update called the model yet. The row only holds the backoff in `next_eligible_at`.
        SKIPPED = "skipped"
        # The model answered a first summary with no profile. The row holds the cost and a skip backoff.
        EMPTY_PROFILE = "empty_profile"

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating this
    # table takes no lock on those parents. Django still cascades a delete of either parent.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")

    # Output: the normalized answer (summary, focus_areas, products, recent_shift) and its embeddable text.
    summary = models.JSONField(null=True, blank=True)
    summary_text = models.TextField(null=True, blank=True)
    generated_at = models.DateTimeField(null=True, blank=True)
    model = models.CharField(max_length=100, null=True, blank=True)
    prompt_version = models.PositiveSmallIntegerField(null=True, blank=True)
    render_version = models.PositiveSmallIntegerField(null=True, blank=True)

    # Accounting of the latest update. Null when the response had no usage or the model has no price.
    tokens_in = models.IntegerField(null=True, blank=True)
    tokens_out = models.IntegerField(null=True, blank=True)
    cost_usd = models.FloatField(null=True, blank=True)
    latency_ms = models.IntegerField(null=True, blank=True)
    # Line counts per section and drop counts per filter rule of the latest update.
    inputs_used = models.JSONField(default=dict, blank=True)
    # Exact fields from `activity_summary/computed.py` over the full window of the latest good update:
    # owned and watched objects with ids, product pages, products and the task count. Carries its own
    # `schema_version`. Null before the first update that computed it.
    computed = models.JSONField(null=True, blank=True)

    status = models.CharField(max_length=20, choices=Status)
    # One of the fixed error strings of `summaries.py`, never model output.
    error = models.CharField(max_length=200, null=True, blank=True)
    # The newest input timestamp the stored summary includes. The next update reads only later rows.
    input_watermark = models.DateTimeField(null=True, blank=True)
    next_eligible_at = models.DateTimeField(null=True, blank=True)
    # The number of the latest successful update, and of its `UserActivitySummaryVersion` row. 0 before the first.
    # `db_default` lets a pod on the earlier release insert a row without this column during a deploy.
    version = models.PositiveIntegerField(default=0, db_default=0)
    # Skips for too few units since the last good update. The skip backoff doubles with each one.
    consecutive_skips = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["team", "user"], name="signals_activity_summary_team_user"),
        ]


class UserActivitySummaryVersion(TeamScopedRootMixin, UUIDModel):
    """One successful update of a `UserActivitySummary`, kept so that versions can be compared.

    Append-only. `update_activity_summary` writes one row per successful update and keeps only the
    latest `max_versions` rows per summary. It does not store the rendered input.
    """

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # Deleting the summary row (opt-out, user or team deletion) deletes its history.
    # The unique constraint leads with this column, so the key needs no index of its own.
    summary_row = models.ForeignKey(
        UserActivitySummary, on_delete=models.CASCADE, related_name="versions", db_index=False
    )
    version = models.PositiveIntegerField()

    summary = models.JSONField()
    summary_text = models.TextField()
    generated_at = models.DateTimeField()
    model = models.CharField(max_length=100)
    prompt_version = models.PositiveSmallIntegerField()
    render_version = models.PositiveSmallIntegerField()
    input_watermark = models.DateTimeField()
    inputs_used = models.JSONField(default=dict, blank=True)
    # See `UserActivitySummary.computed`. Null on versions written before the field existed.
    computed = models.JSONField(null=True, blank=True)
    tokens_in = models.IntegerField(null=True, blank=True)
    tokens_out = models.IntegerField(null=True, blank=True)
    cost_usd = models.FloatField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["summary_row", "version"], name="signals_activity_summary_version_unique"),
        ]


class UserActivitySummaryQueueState(TeamScopedRootMixin, UUIDModel):
    """The queue state of one (team, user) pair of the scheduled activity summary tick.

    The cursors of `activity_summary/queue.py` add new input rows to `pending_units`. The tick picks
    the due pairs in one ordered query and resets the state from the stored summary after an update.
    """

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")

    # New input rows since the last good update. An estimate: the update applies the real filters.
    pending_units = models.IntegerField(default=0)
    # The new input rows weighted by source, with the view part included. The queue's due rule reads this.
    pending_score = models.FloatField(default=0.0)
    # The view part of `pending_score`. The feed computes it again from the view days, so a reopen counts once a day.
    pending_view_score = models.FloatField(default=0.0)
    # Distinct days with an opened object or scene in the window, for the first summary of a view-only pair.
    view_active_days = models.IntegerField(default=0)
    # The MCP part of `pending_score`. The MCP feed computes it again from the buffer, so a record counts once.
    pending_mcp_score = models.FloatField(default=0.0)
    last_activity_at = models.DateTimeField(null=True, blank=True)
    # The pair is due when this is empty or past. A copy of `UserActivitySummary.next_eligible_at`.
    due_at = models.DateTimeField(null=True, blank=True)
    # A copy of `UserActivitySummary.generated_at`, so the queue order needs no join.
    summarized_at = models.DateTimeField(null=True, blank=True)
    # Copies of the stored summary's versions, so the queue finds stale summaries with no join.
    prompt_version = models.PositiveSmallIntegerField(null=True, blank=True)
    render_version = models.PositiveSmallIntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["team", "user"], name="signals_activity_queue_team_user"),
        ]
        indexes = [
            # Covers the pairs with pending units, which are the only pairs `select_pairs` reads.
            models.Index(
                models.ExpressionWrapper(models.Q(summarized_at__isnull=False), output_field=models.BooleanField()),
                models.F("pending_units").desc(),
                models.F("summarized_at").asc(),
                name="signals_activity_queue_order",
                condition=models.Q(pending_units__gt=0),
            ),
        ]


class UserActivitySummaryQueueCursor(models.Model):
    """The read position of one input source of the activity summary queue, over all teams."""

    source = models.CharField(max_length=40, primary_key=True)
    position = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)


class PersonalInboxRanking(TeamScopedRootMixin, UUIDModel):
    """One build of one person's ranked inbox list, from `personal_ranking/logic.py`.

    Every build writes one row, so later readers can reuse the latest row while its `input_hash`
    still matches the current inputs. A build then deletes the person's rows past the newest
    `max_rows_per_person`.
    """

    class Status(models.TextChoices):
        # The model ranked the candidates.
        OK = "ok"
        # The model call failed, timed out or answered outside the schema. The list is in model order.
        FALLBACK = "fallback"
        # No candidates, so no model call.
        EMPTY = "empty"

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    # FKs to the hot posthog_team / posthog_user tables use db_constraint=False so creating this
    # table takes no lock on those parents. Django still cascades a delete of either parent.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    # Covers the candidates with their status, priority, PR state, needs-you facts and score, the summary version, the prompt version and the focus.
    input_hash = models.CharField(max_length=64)
    # The inputs of `input_hash` as one hash per part, from `input_parts`. Null on rows from before the parts.
    input_parts = models.JSONField(null=True, blank=True)
    # Report ids in candidate order.
    candidate_ids = models.JSONField(default=list)
    # Every candidate with its rank, tier and reason, and the folded reports. See `PersonalRankingResult.as_json`.
    result = models.JSONField(default=dict)
    personalized = models.BooleanField(default=False)
    # Null when the person had no ready activity summary.
    activity_summary_version = models.PositiveIntegerField(null=True, blank=True)
    model = models.CharField(max_length=100)
    prompt_version = models.PositiveSmallIntegerField()
    # Null when the response had no usage, or there was no model call.
    tokens_in = models.IntegerField(null=True, blank=True)
    tokens_out = models.IntegerField(null=True, blank=True)
    latency_ms = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status)
    # One of the fixed strings of `personal_ranking/logic.py`, never model output.
    fallback_reason = models.CharField(max_length=100, null=True, blank=True)
    # The last time the scheduled tick found the inputs unchanged, so the list is current as of then.
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        default_manager_name = "all_teams"
        indexes = [
            models.Index(fields=["team", "user", "-created_at"], name="signals_personal_rank_latest"),
        ]


class AnomalyScoringState(TeamScopedRootMixin, UUIDModel):
    """The trained detector artifacts of one insight and model profile of the anomaly scoring tick.

    A train step fits one artifact per series and writes them as one blob to object storage. A score
    step fetches only the newest buckets and scores them with the stored artifacts. See
    `anomaly_scores/state.py`. `$anomaly_score` events stay output only.
    """

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # Not a foreign key: insights belong to another product. A deleted insight leaves a small row behind.
    insight_id = models.BigIntegerField()
    # The model profile, which scoring profiles with the same local part share. See `ScoringProfile.model_profile`.
    profile = models.CharField(max_length=64)
    # The insight as the state was built for it. A change to the interval or the query makes the next visit train.
    # A change to the detector version only makes a retrain due, and the model scores with `scoring` until then.
    interval = models.CharField(max_length=16)
    detector_version = models.CharField(max_length=32)
    query_hash = models.CharField(max_length=32)
    # The local scoring settings that the artifacts were fit with: `min_points` and the detector config.
    scoring = models.JSONField(null=True, blank=True)
    trained_at = models.DateTimeField()
    # The newest scored bucket start over all series. Null when the insight returned no completed bucket.
    scored_through = models.DateTimeField(null=True, blank=True)
    # Stored series that the last score step did not get back. More than half of them makes the next visit train.
    missing_series = models.PositiveIntegerField(default=0)
    # Object storage key of the artifact blob. Keys are never reused, so a loaded blob can be cached by key.
    artifact_key = models.CharField(max_length=255, default="", db_default="")
    # Checked before every load. A mismatch or a missing blob makes the next visit train.
    artifact_sha256 = models.CharField(max_length=64, default="", db_default="")
    # The series keys that the blob has an artifact for.
    series_keys = models.JSONField(default=list, db_default=[])

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "insight_id", "profile"], name="signals_anomaly_scoring_state_unique"
            ),
        ]


class AnomalyScoringDueInsight(TeamScopedRootMixin, UUIDModel):
    """One active insight on the stored due list of the anomaly scoring tick.

    A slow refresh job adds the active insights, removes the ones that left, and sets the usage. The tick
    reads the due rows, and each pick moves its row's `next_due_at`. See `anomaly_scores/due_list.py`.
    """

    # See SignalReportRefund.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # Not a foreign key: insights belong to another product.
    insight_id = models.BigIntegerField()
    interval = models.CharField(max_length=16)
    # The tick picks the row at or after this time. A never-scored insight is due at once.
    next_due_at = models.DateTimeField()
    refreshed_at = models.DateTimeField()
    # Series key to the newest scored bucket start of the series, as an ISO time in UTC.
    series_scored_through = models.JSONField(default=dict, db_default={})
    viewers = models.PositiveIntegerField(default=0)
    has_enabled_alert = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["team", "insight_id"], name="signals_anomaly_due_insight_unique"),
        ]
        indexes = [
            models.Index(fields=["next_due_at"], name="signals_anomaly_due_next_idx"),
        ]


class GitHubMemberMapping(ModelActivityMixin, UUIDModel):
    """Organization-scoped mapping between a GitHub login and a PostHog organization member.

    Maintained by the Self-driving identity and role mapping service so callers across PostHog
    can resolve ``github_login <-> OrganizationMembership`` from indexed Postgres rows without
    calling GitHub or an LLM at read time.
    """

    activity_logging_on_delete = True

    class Status(models.TextChoices):
        VERIFIED = "verified", "Verified"
        CONFIRMED = "confirmed", "Confirmed"
        PROPOSED = "proposed", "Proposed"
        UNMATCHED = "unmatched", "Unmatched"

    # db_constraint=False on FKs targeting hot tables (posthog_organization, posthog_user) avoids
    # SHARE ROW EXCLUSIVE parent locks during table creation while preserving Django cascades.
    organization = models.ForeignKey(
        "posthog.Organization",
        on_delete=models.CASCADE,
        db_constraint=False,
        db_index=False,
        related_name="+",
    )
    organization_member = models.ForeignKey(
        "posthog.OrganizationMembership",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_index=False,
        related_name="+",
    )
    github_login = models.CharField(max_length=255)
    github_user_id = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PROPOSED,
        db_default=Status.PROPOSED,
    )
    confidence = models.FloatField(
        default=1.0,
        db_default=1.0,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
    )
    reason = models.CharField(max_length=500, blank=True, default="", db_default="")
    rejected_organization_member_ids = ArrayField(models.UUIDField(), default=list, blank=True)
    last_evaluated_at = models.DateTimeField(null=True, blank=True)
    role_sync_approved_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "organization",
                Lower("github_login"),
                name="sig_gh_mem_map_org_login_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization_member", "organization"],
                name="sig_gh_mem_map_member_idx",
            ),
            models.Index(
                fields=["organization", "status"],
                name="sig_gh_mem_map_status_idx",
            ),
        ]
