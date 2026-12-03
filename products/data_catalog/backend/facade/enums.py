"""
Exported enums for data_catalog.

These are the pure, Django-free types other layers (presentation, information_schema
loaders, MCP tooling) share. Internal-only constants stay in the implementation.
"""

from enum import StrEnum

from posthog.enums import LabeledStrEnum

# The definition kind for an agent-calculated, markdown-step metric (as opposed to an executable
# query definition). Not a posthog.schema query kind — the query runner never executes it; an agent
# follows the steps. JSX object references inside the markdown are a future expansion.
MARKDOWN_DEFINITION_KIND = "MarkdownDefinition"

# Query kinds an executable metric definition may take, split by how they run. Validation maps each
# kind to its posthog.schema model; execution wraps node kinds in a single-series TrendsQuery (they
# have no query runner of their own); the API picks query throttles from the same split.
HOGQL_DEFINITION_KIND = "HogQLQuery"
NODE_DEFINITION_KINDS = ("EventsNode", "ActionsNode", "DataWarehouseNode")
INSIGHT_DEFINITION_KINDS = ("TrendsQuery", "FunnelsQuery")


class MetricStatus(StrEnum):
    """Persisted lifecycle state of a metric. ``drifted`` is computed at read time, never stored."""

    PROPOSED = "proposed"
    APPROVED = "approved"


class CreatedSource(StrEnum):
    """Who authored a catalog entry, for review context."""

    USER = "user"
    AI_GENERATED = "ai_generated"


class CertificationStatus(StrEnum):
    """Human-vouched trust mark on a warehouse table or view."""

    PROPOSED = "proposed"
    CERTIFIED = "certified"
    DEPRECATED = "deprecated"


class RelationshipStatus(StrEnum):
    """Review state of a proposed join between two warehouse tables."""

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


# Gates every catalog usage surface. While it is off, the usage endpoints answer 404.
USAGE_FLAG_KEY = "data-catalog-usage"
EFFECTIVENESS_FLAG_KEY = "data-catalog-effectiveness"
# The compute gate of the proposed metrics flow. The flag releases to everyone, and its payload
# `{"organization_ids": [...]}` lists the organizations that get the weekly run. It shows nothing to anyone.
PROPOSED_METRICS_COMPUTE_FLAG_KEY = "data-catalog-proposed-metrics-compute"
# The UI gate of the proposed metrics flow, checked for the person who reads the list. The page reads it from the
# list response, so the page makes no flag call of its own.
PROPOSED_METRICS_UI_FLAG_KEY = "data-catalog-proposed-metrics"

# The `source` that scheduled agents (scouts) stamp on the run event and on `$ai_generation`.
# A scout can run one metric many times a day, so usage counts keep scouts apart from every
# headline number.
SCOUT_SOURCE = "self_driving"


class UsageSnapshotStatus(LabeledStrEnum):
    """Lifecycle of one usage scan. A snapshot row is written once per scan and never reused."""

    COMPUTING = "computing", "Computing"
    DONE = "done", "Done"
    ERROR = "error", "Error"


class UsageSection(LabeledStrEnum):
    """One section of a usage snapshot payload. Each scan step writes one section."""

    METRIC_RUNS = "metric_runs", "Metric runs"
    CONVERSATIONS = "conversations", "Conversations"
    ADJUSTED_RUNS = "adjusted_runs", "Adjusted runs"
    TOPICS = "topics", "Topics"
    TABLE_SOURCES = "table_sources", "Table sources"
    UNCOVERED = "uncovered", "Uncovered"


class JudgeRelation(LabeledStrEnum):
    """What the judge decided about an agent query that resembles a catalog metric."""

    SERVES = "serves", "Serves"
    SLICE = "slice", "Slice"
    DIFFERENT = "different", "Different"


class ShapeOutcome(LabeledStrEnum):
    """How a recurring query shape relates to the catalog."""

    COVERED = "covered", "Covered"
    SLICE = "slice", "Slice"
    UNCOVERED = "uncovered", "Uncovered"


# The topic of the sessions that fit no named topic. Its title is fixed, so it says nothing about their questions.
OTHER_TOPIC = "Other"
