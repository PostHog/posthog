"""Contract types for error tracking.

Stable, framework-free frozen dataclasses that define what this product
exposes to the rest of the codebase. No Django imports.

These use ``pydantic.dataclasses.dataclass`` rather than the stdlib variant — same
syntax, same ``is_dataclass()`` compatibility, but with runtime validation on
construction so structural mistakes from mappers or internal callers surface at the
facade boundary instead of producing a malformed payload further downstream.
"""

from dataclasses import field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic.dataclasses import dataclass

from posthog.enums import LabeledStrEnum

ERROR_TRACKING_ISSUE_SEVERITIES = ("low", "medium", "high", "critical")


class BuiltInFilterEvaluation(LabeledStrEnum):
    CLIENT = "client"
    SERVER = "server"


class LifecycleFilterOutcome(LabeledStrEnum):
    """Why compiled lifecycle filters admitted or skipped one issue transition."""

    MATCH = "match"
    EXCLUDED_BY_FILTER = "excluded_by_filter"
    # A filter key needs exception properties that the transition does not carry.
    DATA_UNAVAILABLE = "data_unavailable"
    # Missing bytecode, or bytecode that failed to evaluate.
    FILTER_ERROR = "filter_error"


# Mirrors ErrorTrackingIssue.ResolvedUntil, which the facade cannot import.
class IssueResolvedUntil(LabeledStrEnum):
    """What reopens a resolved issue."""

    NEXT_OCCURRENCE = "next_occurrence", "Next occurrence"
    NEW_RELEASE = "new_release", "New release"


class IssueTrendDirection(LabeledStrEnum):
    NEW = "new"
    INCREASING = "increasing"
    DECREASING = "decreasing"
    STABLE = "stable"


# Keep in sync with products/error_tracking/frontend/scenes/ErrorTrackingScene/banners/sourceMapsFixWizardLogic.ts.
SOURCE_MAPS_DOCS_URL = "https://posthog.com/docs/error-tracking/upload-source-maps"


@dataclass(frozen=True)
class DocumentEmbeddingTable:
    """One per-model embeddings table: the sharded storage table and the Distributed table that reads it."""

    sharded_table: str
    distributed_table: str


@dataclass(frozen=True)
class ExceptionSummary:
    exception_count: int
    ingestion_failure_count: int
    prev_exception_count: int


@dataclass(frozen=True)
class CrashFreeSummary:
    total_sessions: int
    crash_free_rate: float
    crash_free_rate_change: dict | None
    total_sessions_change: dict | None


@dataclass(frozen=True)
class ErrorTrackingIssueAssignee:
    id: int | str | None
    type: str


@dataclass(frozen=True)
class ErrorTrackingIssueCohort:
    id: int
    name: str


@dataclass(frozen=True)
class ErrorTrackingIssueRelease:
    id: UUID
    version: str
    project: str
    created_at: datetime


@dataclass(frozen=True)
class ErrorTrackingExternalReferenceIntegration:
    id: int
    kind: str
    display_name: str


@dataclass(frozen=True)
class ErrorTrackingExternalReference:
    id: UUID
    integration: ErrorTrackingExternalReferenceIntegration
    external_url: str
    external_id: str
    title: str


@dataclass(frozen=True)
class GitHubExternalReferenceJob:
    team_id: int
    installation_id: str
    repository_full_name: str
    number: int
    title: str
    resource_type: Literal["issue", "pull_request"]
    actor_login: str
    issue_id: UUID | None = None
    fingerprint: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (self.issue_id is None) == (self.fingerprint is None):
            raise ValueError("Provide exactly one PostHog issue identifier.")


@dataclass(frozen=True)
class LinearExternalReferenceJob:
    team_id: int
    # The Linear workspace id, which is the `integration_id` of the team's `linear` integration.
    organization_id: str
    # The immutable ticket id survives moves between Linear teams.
    ticket_id: UUID
    actor_id: UUID
    identifier: str
    issue_id: UUID | None = None
    fingerprint: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (self.issue_id is None) == (self.fingerprint is None):
            raise ValueError("Provide exactly one PostHog issue identifier.")


@dataclass(frozen=True)
class LinearStatusSyncJob:
    # The Linear workspace id, which is the `integration_id` of the team's `linear` integration.
    organization_id: str
    # The ticket's identifier first, then any identifiers it had before it moved between Linear teams.
    identifiers: tuple[str, ...]
    # The workflow state the ticket left. The task reads its category to tell a reopen from a move
    # between two open states. None reconciles a newly linked ticket without inferring a reopen.
    previous_state_id: str | None

    def __post_init__(self) -> None:
        if not self.identifiers:
            raise ValueError("Provide at least one Linear issue identifier.")


@dataclass(frozen=True)
class ErrorTrackingFingerprint:
    id: UUID
    fingerprint: str
    issue_id: UUID
    created_at: datetime


@dataclass(frozen=True)
class ErrorTrackingIssueImpact:
    id: UUID
    name: str | None
    description: str | None
    severity: str | None
    is_assigned: bool
    source: str | None
    first_seen: datetime
    last_seen: datetime
    occurrences: int
    users: int
    sessions: int
    daily_occurrences: tuple[int, ...]


@dataclass(frozen=True)
class ErrorTrackingIssuePreview:
    id: UUID
    status: str
    severity: str | None
    name: str | None
    description: str | None
    first_seen: datetime | None
    assignee: ErrorTrackingIssueAssignee | None


class IssueTagColor(LabeledStrEnum):
    # Hue names, not status names such as danger or success, so a team's tag does not read as an alert state.
    BLUE = "blue"
    TEAL = "teal"
    GREEN = "green"
    YELLOW = "yellow"
    ORANGE = "orange"
    RED = "red"
    PINK = "pink"
    PURPLE = "purple"


class IssueTagRuleKind(LabeledStrEnum):
    # Each label says when a rule of the kind applies its tag. The labels must differ from those of the model's
    # Kind choices: the OpenAPI schema names an enum after its class only when no other class has the same
    # (value, label) pairs.
    PROPERTY = "property", "Properties match"
    DECISION_MODEL = "decision_model", "Decision model says yes"


class DecisionModelRuleAvailability(LabeledStrEnum):
    """Whether a project can create decision model tag rules."""

    AVAILABLE = "available"
    AI_DATA_PROCESSING_NOT_APPROVED = "ai_data_processing_not_approved", "AI data processing not approved"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ErrorTrackingIssueTagDefinition:
    key: str
    label: str
    description: str
    color: IssueTagColor | None


@dataclass(frozen=True)
class ErrorTrackingIssueTag:
    key: str
    label: str
    description: str
    color: IssueTagColor | None
    # The tagger that applied the tag. Postgres stores it, the ClickHouse copy of the tags does not.
    source: str | None = None


@dataclass(frozen=True)
class ErrorTrackingIssueTagCorrection:
    tag: ErrorTrackingIssueTag
    # The answer that the correction replaced. Source and probability are None when the issue had no answer.
    previous_source: str | None
    previous_applied: bool
    previous_probability: float | None
    changed: bool


@dataclass(frozen=True)
class ErrorTrackingIssue:
    id: UUID
    status: str
    severity: str | None
    name: str | None
    description: str | None
    first_seen: datetime | None
    assignee: ErrorTrackingIssueAssignee | None
    external_issues: list[ErrorTrackingExternalReference] = field(default_factory=list)
    cohort: ErrorTrackingIssueCohort | None = None
    # None when the tags were not read, so a response leaves the field out.
    tags: list[ErrorTrackingIssueTag] | None = None
    resolved_at: datetime | None = None
    resolved_until: IssueResolvedUntil | None = None
    latest_release: ErrorTrackingIssueRelease | None = None


@dataclass(frozen=True)
class ErrorTrackingIssueUpdate:
    issue: ErrorTrackingIssue
    # Only the fields whose value differs from the stored one, so a no-op update lists nothing.
    changed_fields: list[str]


@dataclass(frozen=True)
class ErrorTrackingIssueMerge:
    result: Literal["merged", "no_source_issues", "stale_issues", "stale_fingerprints"]
    # Source issues that disappeared before the merge locked its rows are not counted.
    merged_issue_count: int


@dataclass(frozen=True)
class ErrorTrackingIssueForAssignmentNotification:
    id: UUID
    team_id: int
    status: str
    name: str | None
    description: str | None


@dataclass(frozen=True)
class ErrorTrackingIssueAssignmentNotification:
    id: UUID
    created_at: datetime
    issue: ErrorTrackingIssueForAssignmentNotification
    assigned_user_id: int | None
    role_id: UUID | None = None
    role_member_user_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class ErrorTrackingSettings:
    adaptive_ingestion_enabled: bool
    project_rate_limit_value: int | None
    project_rate_limit_bucket_size_minutes: int | None
    per_issue_rate_limit_value: int | None
    per_issue_rate_limit_bucket_size_minutes: int | None
    ai_issue_summaries_enabled: bool
    ingestion_enabled: bool
    auto_resolve_after_days: int | None


@dataclass(frozen=True)
class ErrorTrackingSpikeDetectionConfig:
    snooze_duration_minutes: int
    multiplier: int
    threshold: int


@dataclass(frozen=True)
class ErrorTrackingSpikeEventIssue:
    id: UUID
    name: str | None
    description: str | None


@dataclass(frozen=True)
class ErrorTrackingSpikeEvent:
    id: UUID
    issue: ErrorTrackingSpikeEventIssue
    detected_at: datetime
    computed_baseline: float
    current_bucket_value: int


@dataclass(frozen=True)
class ErrorTrackingRelease:
    id: UUID
    hash_id: str
    team_id: int
    created_at: datetime
    metadata: dict | None
    version: str
    project: str


@dataclass(frozen=True)
class ErrorTrackingSymbolSet:
    id: UUID
    ref: str
    team_id: int
    created_at: datetime
    last_used: datetime | None
    failure_reason: str | None
    has_uploaded_file: bool
    release: ErrorTrackingRelease | None


@dataclass(frozen=True)
class ErrorTrackingSymbolSetDownload:
    has_file: bool
    url: str | None


@dataclass(frozen=True)
class ErrorTrackingStackFrame:
    id: UUID
    raw_id: str
    created_at: datetime
    contents: dict
    resolved: bool
    context: dict | None
    symbol_set_ref: str | None
    release: ErrorTrackingRelease | None


@dataclass(frozen=True)
class ErrorTrackingRuleAssignee:
    type: str
    id: int | UUID


@dataclass(frozen=True)
class ErrorTrackingAssignmentRule:
    id: UUID
    filters: dict
    assignee: ErrorTrackingRuleAssignee | None
    order_key: int
    disabled_data: dict | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingSeverityRule:
    id: UUID
    filters: dict
    severity: Literal["low", "medium", "high", "critical"]
    order_key: int
    disabled_data: dict | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingIssueTagRule:
    id: UUID
    key: str
    label: str
    description: str
    color: IssueTagColor | None
    kind: IssueTagRuleKind
    # The yes/no question of a decision model rule. Empty for a property rule.
    question: str
    # An empty filter group for a decision model rule.
    filters: dict
    version: int
    order_key: int
    disabled_data: dict | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingIssueTagRuleList:
    results: list[ErrorTrackingIssueTagRule]
    decision_model_rule_availability: DecisionModelRuleAvailability


@dataclass(frozen=True)
class ErrorTrackingGroupingRuleIssue:
    id: UUID
    name: str | None


@dataclass(frozen=True)
class ErrorTrackingGroupingRule:
    id: UUID
    filters: dict
    assignee: ErrorTrackingRuleAssignee | None
    description: str | None
    issue: ErrorTrackingGroupingRuleIssue | None
    order_key: int
    disabled_data: dict | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingSuppressionRule:
    id: UUID
    filters: dict
    order_key: int
    disabled_data: dict | None
    sampling_rate: float
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingBuiltInFilter:
    key: str
    name: str
    description: str
    evaluation: BuiltInFilterEvaluation
    enabled: bool
    disabled_reason: str | None


@dataclass(frozen=True)
class ErrorTrackingBypassRule:
    id: UUID
    filters: dict
    order_key: int
    disabled_data: dict | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingIssueBasics:
    id: UUID
    name: str | None
    description: str | None
    status: str
    severity: str | None
    created_at: datetime
    # Earliest across all fingerprints, merged ones included.
    first_seen: datetime | None


@dataclass(frozen=True)
class ErrorTrackingRecommendation:
    id: UUID
    type: str
    meta: dict
    completed: bool
    status: str
    computed_at: datetime | None
    dismissed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SymbolsPlatform(LabeledStrEnum):
    JAVASCRIPT = "javascript", "JavaScript"
    JAVA = "java", "Android"
    NATIVE = "native", "iOS and native"


class MissingSymbolsReason(LabeledStrEnum):
    CHUNK_NOT_UPLOADED = "chunk_not_uploaded", "Source map not uploaded"
    NO_SOURCE_MAP_LINKED = "no_source_map_linked", "Script links no source map"
    FILE_NOT_REACHABLE = "file_not_reachable", "Script or source map not reachable"
    INVALID_SOURCE_MAP = "invalid_source_map", "Source map URL returns something else"
    TOO_LARGE_TO_FETCH = "too_large_to_fetch", "Too large to fetch"
    BUNDLE_NOT_INJECTED = "bundle_not_injected", "Bundle not processed by the PostHog CLI"
    MAPPING_NOT_UPLOADED = "mapping_not_uploaded", "Mapping file not uploaded"
    DSYM_NOT_UPLOADED = "dsym_not_uploaded", "dSYM not uploaded"
    DEBUG_SYMBOLS_NOT_UPLOADED = "debug_symbols_not_uploaded", "Debug symbols not uploaded"


@dataclass(frozen=True)
class MissingSymbolsIssue:
    """An issue whose recent exceptions contain frames from one missing-symbols example."""

    id: UUID
    name: str | None
    description: str | None
    occurrences: int


@dataclass(frozen=True)
class MissingSymbolsStackFrame:
    function: str | None
    source: str | None
    line: int | None
    column: int | None
    in_app: bool
    missing_symbols: bool


@dataclass(frozen=True)
class MissingSymbolsExampleException:
    # The issue page opens this event from the issue ID, the fingerprint and the timestamp.
    issue_id: UUID | None
    fingerprint: str
    timestamp: datetime
    type: str | None
    value: str | None
    # Most recent call first, the order the issue page shows.
    frames: list[MissingSymbolsStackFrame]


@dataclass(frozen=True)
class MissingSymbolsExample:
    """Frames from one file or build that miss the same symbols, for the same reason."""

    reason: MissingSymbolsReason
    location: str | None
    symbol_id: str | None
    http_status: int | None
    frames: int
    # The issues with the most occurrences. `issue_count` counts them all.
    issues: list[MissingSymbolsIssue]
    issue_count: int
    # True when the scan searched only a sample of the frames or stopped at its fingerprint limit,
    # so `issue_count` is a lower bound.
    issue_count_capped: bool
    example_exception: MissingSymbolsExampleException | None


@dataclass(frozen=True)
class MissingSymbolsExamples:
    platform: SymbolsPlatform
    lookback_hours: int
    # False when the exception lookup failed, so the issues and examples are unknown rather than absent.
    exceptions_loaded: bool
    results: list[MissingSymbolsExample]


@dataclass(frozen=True)
class FrameMissingSymbols:
    """A stack frame that stays minified or unsymbolicated until its symbols are uploaded."""

    # In the `hash/part` form that events use for frame IDs.
    raw_id: str
    platform: SymbolsPlatform
    reason: MissingSymbolsReason


@dataclass(frozen=True)
class MissingSymbolsReasonCount:
    reason: MissingSymbolsReason
    platform: SymbolsPlatform
    frames: int


@dataclass(frozen=True)
class StackTraceMissingSymbols:
    """The in-app frames of one event that stay minified or unsymbolicated until symbols are uploaded."""

    frames: int
    in_app_frames: int
    # Most frames first.
    reasons: list[MissingSymbolsReasonCount]


@dataclass(frozen=True)
class ErrorTrackingAlertDestination:
    id: UUID
    channel_type: str
    integration_id: int | None
    config: dict
    last_delivered_at: datetime | None
    last_failure_at: datetime | None
    last_error: str
    consecutive_failures: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingAlert:
    id: UUID
    name: str
    enabled: bool
    triggers: list[str]
    filters: dict
    throttle_seconds: int
    destinations: list[ErrorTrackingAlertDestination]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ErrorTrackingIssueSummary:
    issue_id: UUID
    what_happened: str
    # A hypothesis, never a finding.
    likely_cause: str
    who_is_affected: str
    suggested_next_step: str
    model: str
    generated_at: datetime
    # When generation last wrote the summary.
    checked_at: datetime


class ErrorTrackingAIFeature(LabeledStrEnum):
    ISSUE_SUMMARIES = "issue_summaries"


class IssueSummaryStatus(LabeledStrEnum):
    READY = "ready"
    NOT_GENERATED = "not_generated"
    UNAVAILABLE = "unavailable"


class IssueSummaryUnavailableReason(LabeledStrEnum):
    RESTRICTED = "restricted"
    DISABLED = "disabled"
    AI_NOT_APPROVED = "ai_not_approved"
    SETTING_OFF = "setting_off"


@dataclass(frozen=True)
class IssueSummaryRead:
    status: IssueSummaryStatus
    summary: ErrorTrackingIssueSummary | None
    # Set only when the status is unavailable.
    reason: IssueSummaryUnavailableReason | None


class IssueSummarizeOutcome(LabeledStrEnum):
    READY = "ready"
    DISABLED = "disabled"
    RESTRICTED = "restricted"
    SETTING_OFF = "setting_off"
    AI_NOT_APPROVED = "ai_not_approved"
    OUT_OF_CREDITS = "out_of_credits"
    RATE_LIMITED = "rate_limited"
    IN_PROGRESS = "in_progress"
    ISSUE_MISSING = "issue_missing"
    NO_EXCEPTION = "no_exception"
    FAILED = "failed"


@dataclass(frozen=True)
class IssueSummarize:
    outcome: IssueSummarizeOutcome
    # Set only when the outcome is ready.
    summary: ErrorTrackingIssueSummary | None


class SentryMigrationCategory(LabeledStrEnum):
    RATE_LIMIT = "rate_limit", "Rate limit"
    ERROR_MESSAGE = "error_message", "Error message filter"
    RELEASE = "release", "Release filter"
    INBOUND_FILTER = "inbound_filter", "Inbound filter"


class SentryMigrationFit(LabeledStrEnum):
    GOOD = "good", "Good"
    PARTIAL = "partial", "Partial"
    UNSUPPORTED = "unsupported", "Unsupported"


@dataclass(frozen=True)
class SentryConnection:
    """Credentials for one Sentry API. The token is used for the request and never stored."""

    auth_token: str = field(repr=False)
    base_url: str


@dataclass(frozen=True)
class SentryProjectRef:
    organization_slug: str
    project_slug: str
    # Sentry hosts each organization in a region, for example https://de.sentry.io.
    region_url: str | None


@dataclass(frozen=True)
class SentryProject:
    organization_slug: str
    organization_name: str
    project_slug: str
    project_name: str
    platform: str | None
    region_url: str | None


@dataclass(frozen=True)
class SentryMigrationRateLimit:
    value: int
    bucket_size_minutes: int


@dataclass(frozen=True)
class SentryMigrationBuiltInFilter:
    """An automatic suppression rule that PostHog maintains, which the import turns on."""

    key: str
    name: str
    description: str
    # Short points on what the PostHog rule adds to the Sentry filter, or does differently.
    compared_with_sentry: tuple[str, ...]


@dataclass(frozen=True)
class SentryMigrationItem:
    """One Sentry setting and the PostHog configuration it becomes."""

    id: str
    category: SentryMigrationCategory
    sentry_setting: str
    sentry_value: str
    fit: SentryMigrationFit
    note: str | None
    suppression_rule_filters: dict[str, Any] | None
    rate_limit: SentryMigrationRateLimit | None
    built_in_filter: SentryMigrationBuiltInFilter | None
    already_in_posthog: bool
    limits_other_client_keys: bool = False

    @property
    def importable(self) -> bool:
        return self.fit != SentryMigrationFit.UNSUPPORTED


@dataclass(frozen=True)
class SentryMigrationResult:
    suppression_rules_created: int
    built_in_filters_enabled: int
    rate_limit_updated: bool
