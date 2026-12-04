"""Cross-product value contracts exposed by data_catalog."""

from collections.abc import Callable
from dataclasses import field
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic.dataclasses import dataclass

from posthog.dataclasses import frozen

from .enums import JudgeRelation, ShapeOutcome, UsageSection, UsageSnapshotStatus

if TYPE_CHECKING:
    from posthog.models import Team, User


@dataclass(frozen=True)
class MetricListFilters:
    """Filters the metric list applies, with or without a search."""

    status: str | None = None
    definition_kind: str | None = None


@dataclass(frozen=True)
class MetricSummary:
    id: UUID
    name: str
    display_name: str
    definition_kind: str | None
    referenced_table_names: list[str]


@dataclass(frozen=True)
class HogQLMetricDefinition:
    query: str
    values: dict[str, object]


@dataclass(frozen=True)
class MetricRead:
    summary: MetricSummary
    hogql_definition: HogQLMetricDefinition | None


@dataclass(frozen=True)
class MetricBulkOwnerChange:
    updated_ids: list[UUID]
    skipped_ids: list[UUID]


@dataclass(frozen=True)
class MetricRunCounts:
    """Runs of one catalog metric in the scan window, counted from the run event."""

    metric_id: UUID
    # Keyed by the run event's `source` (web, mcp, slack, ...), so a new surface needs no contract
    # change. Scout runs never appear here; they are in `scout_runs`.
    direct_runs: dict[str, int]
    direct_people: int
    scout_runs: int


@dataclass(frozen=True)
class AdjustedRun:
    """One agent query the judge matched to a catalog metric, and whether the agent read that metric first."""

    metric_id: UUID
    read_metric_first: bool
    relation: JudgeRelation
    intent: str
    sql: str
    reasoning: str
    occurred_at: datetime
    session_id: str | None
    is_scout: bool


@dataclass(frozen=True)
class TopicCoverage:
    """What a topic's sessions that asked for a metric ended up with. Each session counts once."""

    metric: int
    table: int
    nothing: int


@dataclass(frozen=True)
class TopicCluster:
    title: str
    description: str
    session_count: int
    people: int
    coverage: TopicCoverage
    # The tables and views that the topic's sessions read, or None when the scan could not trace one session,
    # and on scans before the field. The API does not return this field; each read uses it to hide the topic.
    tables: list[str] | None = None


@dataclass(frozen=True)
class TopicSessionCounts:
    """What the sampled sessions did with data. Only analysis sessions fall into topics."""

    analysis: int
    lookup: int
    automation: int
    unclear: int
    unread: int
    coverage_unchecked: int = 0


@dataclass(frozen=True)
class TableSource:
    """A table or view that agents found through its description and then queried, across the whole window."""

    name: str
    sessions: int
    people: int


@dataclass(frozen=True)
class UncoveredGroup:
    """A recurring query shape, grouped by measure fingerprint, with its catalog outcome.

    People and runs leave out scouts (scheduled agents).
    """

    fingerprint_digest: str
    measure: str
    outcome: ShapeOutcome
    matched_metric_id: UUID | None
    distinct_people: int
    built: int
    sample_sql: str
    draft_name: str | None
    draft_description: str | None
    draft_definition: str | None = None
    views: int = 0
    complexity: int = 0
    # Zero on scans before the field, which ranked by complexity first.
    priority: float = 0.0


@dataclass(frozen=True)
class TokenScopes:
    """Whether the caller's token covers insights and dashboards. A session covers both."""

    insights: bool = True
    dashboards: bool = True


@dataclass(frozen=True)
class ChartSource:
    """A saved chart that ran a proposed metric's queries. People include anyone who only viewed it."""

    insight_short_id: str
    insight_name: str
    dashboard_id: int | None
    dashboard_name: str | None
    people: int


@dataclass(frozen=True)
class SurfaceSource:
    """A place in the web app that ran a proposed metric's queries outside a saved chart."""

    product: str
    people: int
    runs: int


@dataclass(frozen=True)
class AgentSource:
    people: int
    sessions: int
    runs: int


@dataclass(frozen=True)
class ProposedMetric:
    """One proposal, with the measures it merges and where people use them.

    People are distinct across the measures. Runs are the largest measure's runs, because
    one query can compute several measures of a proposal.
    """

    name: str
    description: str
    definition: str
    measures: int
    people: int
    built: int
    charts: list[ChartSource]
    other_charts: int
    surfaces: list[SurfaceSource]
    agents: AgentSource | None
    views: int = 0
    complexity: int = 0
    # Zero on scans before the field, which ranked by complexity first.
    priority: float = 0.0
    # The fingerprint digests of the merged measures. A read hides the proposal when it hides one of them.
    # The API does not return them.
    fingerprint_digests: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class SuggestedMetric:
    """One row of the Suggested list: a proposal, or a measure that no catalog metric covers.

    The scan stores the rows ranked, so a read only filters them for the reader.
    A measure that a proposal merges has its own row too. A read shows it only when it hides the proposal.
    """

    key: str
    is_proposal: bool
    name: str | None
    measure: str | None
    description: str
    sql: str
    measures: int
    outcome: ShapeOutcome
    matched_metric_id: UUID | None
    complexity: int
    priority: float
    people: int
    built: int
    views: int
    charts: list[ChartSource]
    other_charts: int
    surfaces: list[SurfaceSource]
    agents: AgentSource | None
    # For a measure that a proposal merges, the key of that proposal. A read hides the measure when it shows the proposal.
    proposal_key: str | None
    # Every table that the row's stored SQL names, and for a proposal also the SQL of each measure it merges.
    # None when some of that SQL does not parse or was cut, so a reader with a denied table never sees the row.
    tables: list[str] | None


@dataclass(frozen=True, kw_only=True)
class SuggestedMetricsPage:
    """One page of the Suggested list of the newest finished scan, as one reader may see it."""

    window_start: datetime
    window_end: datetime
    computed_at: datetime | None
    # The rows that the reader may see and that match the search, across all pages.
    count: int
    results: list[SuggestedMetric]
    # Why the scan step that builds the list failed. None when the step did not fail.
    failure_reason: str | None


@dataclass(frozen=True)
class ListedSuggestion:
    """One entry of the proposed metrics list. ``id`` names the stored row that holds the proposal."""

    id: UUID
    proposal: ProposedMetric


@dataclass(frozen=True)
class ListedSuggestionEntry:
    """The suggestions whose names are equal up to case and white space. The first variant ranks highest."""

    name: str
    variants: list[ListedSuggestion]


@dataclass(frozen=True)
class SectionFailure:
    """A scan step that failed after its retries. Its section stays None."""

    section: UsageSection
    reason: str


@dataclass(frozen=True)
class UsageSnapshotPayload:
    """The stored body of a usage snapshot. Each scan step writes its own section, so a section
    stays None until its step has run, and stays None when its step fails."""

    metric_runs: list[MetricRunCounts] | None = None
    # Session ids that one agent conversation spans, for conversations that span more than one. The
    # API does not return this section; later steps read it to count and match per conversation.
    conversations: list[list[str]] | None = None
    adjusted_runs: list[AdjustedRun] | None = None
    topics: list[TopicCluster] | None = None
    topic_sessions: TopicSessionCounts | None = None
    table_sources: list[TableSource] | None = None
    uncovered: list[UncoveredGroup] | None = None
    proposed_metrics: list[ProposedMetric] | None = None
    failed_sections: list[SectionFailure] = field(default_factory=list)


@dataclass(frozen=True)
class UsageSnapshotSummary:
    id: UUID
    status: UsageSnapshotStatus
    error_message: str
    window_start: datetime
    window_end: datetime
    judge_model: str
    computed_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class UsageSnapshotDetail(UsageSnapshotSummary):
    payload: UsageSnapshotPayload
    hidden_topics: int = 0


@dataclass(frozen=True)
class MetricUsage:
    """One metric's slice of a snapshot, assembled at read time."""

    metric_id: UUID
    snapshot_id: UUID
    window_start: datetime
    window_end: datetime
    computed_at: datetime | None
    runs: MetricRunCounts | None
    adjusted_runs: list[AdjustedRun]
    failed_sections: list[SectionFailure]


@frozen
class DigestRow:
    """One row of a project's section in the weekly data catalog email; `path` is relative to the project."""

    noun: str
    count: int
    new_count: int
    sample_names: list[str]
    path: str


@frozen
class DigestSource:
    """Rows a product adds to the weekly data catalog email, declared in `DIGEST_SOURCES` in `backend/facade/data_catalog_digest.py`."""

    name: str
    rows: Callable[["Team", "User", datetime], list[DigestRow]]
    teams_with_rows: Callable[[list["Team"]], set[int]]
