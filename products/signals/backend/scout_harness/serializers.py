"""DRF serializers for the Signals agent harness HTTP surface.

These serializers shape the harness-internal tools (`search_recent_runs`,
`get_run`, `search_scratchpad`, `remember`, `forget`, `emit_finding`,
`list_notes`, `leave_note`) for MCP exposure. They mirror the dataclasses
returned by the underlying functions in `scout_harness/tools/` so the wire
shape and Python shape stay in lockstep.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.db import models
from django.utils import timezone

import structlog
import posthoganalytics
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from pydantic import ValidationError as PydanticValidationError
from rest_framework import exceptions, serializers
from rest_framework.fields import empty

from posthog.api.shared import UserBasicSerializer
from posthog.event_usage import groups
from posthog.exceptions import InsufficientScope
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.permissions import get_authenticator_scopes, scopes_missing_after_legacy_fallback
from posthog.slack.formatting import channel_id_from_target
from posthog.temporal.oauth import SCOUT_DEFAULT_WRITE_SCOPES, SCOUT_GRANTABLE_WRITE_SCOPES

from products.signals.backend.activity_summary.search import MAX_MEMBER_ACTIVITY_OBJECTS, MAX_MEMBERS_WITH_ACTIVITY
from products.signals.backend.artefact_schemas import (
    MAX_PULL_REQUESTS_PER_WRITE,
    MAX_REPORT_LINK_REASON_LENGTH,
    MAX_REPORT_LINKS_PER_WRITE,
    MAX_SOURCE_ISSUES_PER_WRITE,
    ActionabilityChoice,
    Priority,
)
from products.signals.backend.background_pilot import OPT_OUT_DISABLED, capture_background_scout_opted_out
from products.signals.backend.enums import SIGNAL_SOURCE_PRODUCT_VALUES, ReportLinkKind, ToolPreset
from products.signals.backend.models import (
    DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY,
    SignalReport,
    SignalReportCheck,
    SignalReportMonitoringResult,
    SignalScoutConfig,
    SignalScoutEmission,
    SignalScoutMessage,
    SignalScoutMessageDelivery,
    SignalScratchpadRevision,
    scout_lists_reports_in_inbox,
)
from products.signals.backend.presentation.scout_suggestion_serializers import ScoutOrigin
from products.signals.backend.report_access import may_read_reports
from products.signals.backend.report_brief import MAX_REPORT_BRIEF_LENGTH, MAX_REPORT_BRIEF_REQUEST_LENGTH
from products.signals.backend.report_charts import MAX_REPORT_CHARTS
from products.signals.backend.report_check_final_agents import MonitoringScoutResult
from products.signals.backend.report_discussions import (
    DEFAULT_DISCUSSIONS_LIMIT,
    DEFAULT_DISCUSSIONS_SINCE,
    MAX_DISCUSSIONS_LIMIT,
    DiscussionSource,
    ReportInvolvement,
)
from products.signals.backend.report_metrics import MAX_LIVE_METRIC_QUERY_POINTS, MAX_REPORT_METRICS
from products.signals.backend.report_prompts import (
    MAX_SUGGESTED_PROMPT_LENGTH,
    MAX_SUGGESTED_PROMPT_REQUEST_LENGTH,
    MAX_SUGGESTED_PROMPTS,
    MAX_SUGGESTED_PROMPTS_PER_REQUEST,
)
from products.signals.backend.report_scout_notes import MAX_REPORT_NOTE_TEXT_LENGTH
from products.signals.backend.scout_harness.config_registry import CRON_SCHEDULE_MAX_LENGTH, cron_schedule_error
from products.signals.backend.scout_harness.derived_metadata import DERIVED_FLAG_KEYS, DERIVED_METADATA_KEY
from products.signals.backend.scout_harness.fleet_sync import SYNC_SURFACES
from products.signals.backend.scout_harness.lazy_seed import (
    canonical_skill_names,
    canonical_structured_output_schema_for,
)
from products.signals.backend.scout_harness.limits import MAX_RUN_NOTE_CHARS
from products.signals.backend.scout_harness.message_routes import (
    MAX_MESSAGE_BODY_LENGTH,
    MAX_MESSAGE_ROUTES,
    MAX_MESSAGE_TITLE_LENGTH,
    MAX_ROUTE_KEY_LENGTH,
    MAX_ROUTE_TARGETS,
    MAX_ROUTE_WHEN_LENGTH,
    MESSAGE_TARGET_SLACK_CHANNEL,
    MESSAGE_TARGET_SLACK_DM,
    ROUTE_KEY_RE,
    SLACK_CHANNEL_TARGET_RE,
    ScoutMessageCap,
    resolve_scout_message_cap,
)
from products.signals.backend.scout_harness.model_selection import scout_model_config_enabled, scout_model_pin_catalog
from products.signals.backend.scout_harness.note_targets import PIPELINE_AUDIENCES
from products.signals.backend.scout_harness.precheck import (
    PRECHECK_MAX_QUERY_LENGTH,
    PRECHECK_MAX_ROWS,
    PRECHECK_TIMEOUT_S,
    EffectivePrecheck,
    parse_precheck_query,
    resolve_effective_precheck,
)
from products.signals.backend.scout_harness.skill_loader import reserved_scout_name_error
from products.signals.backend.scout_harness.slack_delivery import (
    MAX_SCOUT_SLACK_DM_TARGETS,
    find_project_slack_integration,
)
from products.signals.backend.scout_harness.spend_limits import (
    ScoutSpendLimitState,
    has_spend_limit,
    scout_spend_limit_enabled,
    spend_limit_states,
)
from products.signals.backend.scout_harness.tags import slugify_tag
from products.signals.backend.scout_harness.team_limits import team_config_layers_for_team
from products.signals.backend.scout_harness.tool_catalogue import SCOUT_RUN_CONTEXT_TOOLS, get_scout_tool_catalogue
from products.signals.backend.scout_harness.tools.checks import MAX_CHECK_EXPLANATION_LENGTH
from products.signals.backend.scout_harness.tools.emit import (
    MAX_FINDING_ID_LENGTH,
    MAX_TAG_LENGTH,
    MAX_TAGS_PER_FINDING,
)
from products.signals.backend.scout_harness.tools.lighthouse import (
    DEFAULT_FORM_FACTOR,
    FORM_FACTORS,
    MAX_AUDITS_PER_RUN,
)
from products.signals.backend.scout_harness.tools.messages import (
    MAX_DEDUPE_KEY_LENGTH,
    MAX_MESSAGES_LIST_LIMIT,
    SendMessageOutcome,
)
from products.signals.backend.scout_harness.tools.notes import MAX_NOTE_CONTENT_LENGTH, MAX_NOTES_LIST_LIMIT
from products.signals.backend.scout_harness.tools.report import (
    MAX_EVIDENCE_DESCRIPTION_LENGTH,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    MAX_REPORT_SIGNALS,
    MAX_REPORT_SUMMARY_LENGTH,
    MAX_REPORT_TITLE_LENGTH,
    MAX_SUGGESTED_REVIEWERS,
)
from products.signals.backend.scout_harness.tools.report_quality import (
    ReportQualityHintField,
    ReportQualityHintSeverity,
)
from products.signals.backend.scout_harness.tools.runs import (
    DEFAULT_FINDINGS_WINDOW_HOURS,
    DEFAULT_RUNS_PER_SCOUT,
    DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS,
    MAX_FINDINGS_WINDOW_HOURS,
    MAX_RUNS_PER_SCOUT,
    MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS,
    RUN_SUMMARY_LEAD_CHARS,
    STALENESS_INTERVAL_MULTIPLE,
    RunStatusFilter,
    run_summary_lead,
)
from products.signals.backend.scout_harness.tools.scratchpad import MAX_SCRATCHPAD_CONTENT_LENGTH
from products.signals.backend.scout_harness.tools.structured_output import (
    MAX_RECORDS_PER_CALL,
    MAX_SUBJECT_LENGTH,
    StructuredOutputSchemaError,
    validate_structured_output_schema,
)
from products.signals.backend.scout_report_actions import (
    MAX_SCOUT_REPORT_ACTIONS_PER_DAY,
    SCOUT_GRANTABLE_REPORT_ACTIONS,
)
from products.signals.backend.serializers import (
    ReportChartSerializer,
    ReportMetricWriteSerializer,
    ReviewerProposalSerializer,
    SignalReportCheckWriteSerializer,
)
from products.signals.backend.source_issues import parse_source_issue_url
from products.signals.backend.spend_billing import scout_skill_spend_exempt
from products.skills.backend.api.skill_serializers import (
    MAX_SKILL_FILE_COUNT,
    SPEC_DESCRIPTION_MAX_LENGTH,
    LLMSkillFileInputSerializer,
    validate_new_skill_name_value,
    validate_skill_body_size,
    validate_skill_name_value,
)
from products.skills.backend.models.skills import LLMSkill
from products.tasks.backend.facade import api as tasks_facade

logger = structlog.get_logger(__name__)

# --- Run history -----------------------------------------------------------


@extend_schema_field(
    {
        "type": "object",
        "properties": {
            "harness_prompt_version": {"type": "string"},
            "report_channel": {"type": "string"},
            "skill_origin": {"type": "string"},
            "github_guidance": {"type": "boolean"},
            "business_knowledge_maintained": {"type": "boolean"},
            "model": {"type": "string"},
            "runtime_adapter": {"type": "string"},
            "reasoning_effort": {"type": "string"},
            "service_tier": {"type": "string"},
            "network_access": {"type": "string"},
            "write_scopes": {"type": "array", "items": {"type": "string"}},
            "report_actions": {"type": "array", "items": {"type": "string"}},
            "report_action_starts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "at": {"type": "string"},
                        "report_id": {"type": "string"},
                        "action": {"type": "string"},
                    },
                },
            },
            "triggered_by": {"type": "string"},
            "run_note": {"type": "string"},
            # Closed and fully required, unlike the parent: the region is written whole or not at
            # all, so every flag is present whenever the object is. Leaving it open would generate
            # a `[key: string]: boolean` index signature that the optional named flags cannot
            # satisfy, which fails frontend typechecking.
            DERIVED_METADATA_KEY: {
                "type": "object",
                "properties": {key: {"type": "boolean"} for key in DERIVED_FLAG_KEYS},
                "required": list(DERIVED_FLAG_KEYS),
            },
        },
        # Older rows predate these keys and future runner-stamped dimensions land here before the
        # schema catches up, so the object stays open rather than closed.
        "additionalProperties": True,
    }
)
class RunMetadataField(serializers.DictField):
    """The run row's public `metadata`: runner-stamped keys at the top level plus the nested
    `derived` map of harness-computed booleans.

    The known keys are spelled out so generated TypeScript and MCP consumers get real types
    instead of `unknown` on every value. `DictField(child=CharField())` is what this replaced,
    and it coerced the nested `derived` map to its string repr on the way out, turning a queryable
    object into unparseable prose. Output-only: writes come from the runner at creation and from
    `derived_metadata.stamp_derived_metadata` at finalize, never through this field.

    The dispatch-time `structured_output_schema` snapshot is stripped on the way out: it exists
    for record validation (`_resolve_schema` reads the row directly), can be 20 KB, and would
    otherwise repeat on every row of a run listing — megabytes of schema text no run consumer
    needs, in responses scouts read inside their own prompts.
    """

    def to_representation(self, value: Any) -> Any:
        data = super().to_representation(value)
        if isinstance(data, dict):
            data.pop("structured_output_schema", None)
            if not self.context.get("may_read_reports", False) and (
                data.get("triggered_by") in ("check", "monitoring") or data.get("check_id") is not None
            ):
                data.pop("run_note", None)
        return data


class SignalScoutRunSummarySerializer(serializers.Serializer):
    """Lightweight projection of a `SignalScoutRun` row used by `search-recent-runs`.

    Status and timestamps flow from the linked `tasks.TaskRun`.
    """

    total_spend = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Accounted customer spend in USD cents, including fractional cents. May be partial; null for untracked runs.",
    )
    run_id = serializers.CharField(help_text="UUID of the bridge row.")
    skill_name = serializers.CharField(
        help_text="Canonical skill name the run executed (e.g. `signals-scout-general`)."
    )
    skill_version = serializers.IntegerField(help_text="Skill version snapshotted at run start.")
    status = serializers.ChoiceField(
        # Value-only literals so drf-spectacular reuses the existing `RunStatusEnum` override
        # (label-bearing TaskRun.Status choices would resolve to `TaskRunStatusEnum` instead).
        choices=["not_started", "queued", "in_progress", "completed", "failed", "cancelled"],
        help_text="Status from the linked TaskRun.",
    )
    created_at = serializers.CharField(
        help_text=(
            "ISO-8601 timestamp the bridge row was created — the field `date_from` / `date_to` "
            "filter and order on. Use this (not `started_at`) as the `date_to` cursor when walking "
            "past the 100-row cap, so runs created in the gap between a boundary run's TaskRun and "
            "its bridge row aren't skipped."
        ),
    )
    started_at = serializers.CharField(help_text="ISO-8601 timestamp the TaskRun was created.")
    completed_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the TaskRun completed; null while still running.",
    )
    task_id = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="UUID of the Tasks `Task` the scout span ran inside.",
    )
    task_run_id = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="UUID of the Tasks `TaskRun`. Pairs with `task_id` to deep-link.",
    )
    task_url = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="Relative deep-link to the Tasks UI for this run, e.g. `/project/{team_id}/tasks/{task_id}?runId={task_run_id}`.",
    )
    summary = serializers.CharField(
        allow_blank=True,
        help_text=(
            "One-paragraph close-out the scout wrote at end-of-run. Empty string for "
            "runs that errored before close-out. The dedupe key for non-emitting runs."
        ),
    )
    summary_lead = serializers.SerializerMethodField(
        help_text=(
            f"The start of `summary` on one line, at most {RUN_SUMMARY_LEAD_CHARS} characters, ending in `…` "
            "when the summary is longer. Read the whole summary with the run detail."
        ),
    )
    error = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Full `error_message` from the linked TaskRun, surfaced only for failed/cancelled runs "
            "(null otherwise, including on success). Use `failure_reason` for a concise scan-friendly summary."
        ),
    )
    failure_reason = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Concise derived reason the run didn't complete cleanly — the first line of `error` "
            "(bounded), or a status-derived fallback. Null unless the run terminated failed/cancelled. "
            "Read this to see at a glance *why* a run emitted nothing without pulling full stack traces."
        ),
    )
    emitted_count = serializers.IntegerField(
        help_text=(
            "Number of findings this run actually emitted to the inbox. 0 for runs that "
            "investigated but surfaced nothing, or ran dry-run / before AI approval. "
            "`> 0` means the run produced at least one `Signal`."
        ),
    )
    emitted_finding_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "The `finding_id`s behind `emitted_count`, in emit order. Each maps to a "
            "`Signal` with `source_id = run:<run_id>:finding:<finding_id>`. Empty for "
            "non-emitting runs."
        ),
    )
    emitted_report_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "The `SignalReport` ids this run authored directly via the `emit_report` channel, in emit "
            "order. Separate from `emitted_finding_ids` (weak `emit_signal` findings) — a report-authoring "
            "scout writes a full report here instead. Empty for runs that authored no report."
        ),
    )
    edited_report_ids = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "The `SignalReport` ids this run mutated via the `edit_report` channel (rewrote title/summary "
            "and/or appended a note), deduped. Distinct from `emitted_report_ids`: edit can target any "
            "inbox report, so these are generally not reports the run authored. Empty for runs that "
            "edited no report."
        ),
    )
    # Defaulted because saved private trial runs predate the field and are served from their snapshot.
    sent_message_count = serializers.IntegerField(
        read_only=True,
        default=0,
        help_text=(
            "Messages this run sent through its scout's message routes. Queued, dry-run and dropped "
            "messages are not counted."
        ),
    )
    metadata = RunMetadataField(
        help_text=(
            "Scout-owned per-run context, in two regions. Top-level keys are stamped by the runner "
            "at run start. Always present: `harness_prompt_version` (id of the harness prompt build "
            "the run was given), `report_channel` (which report tools the run held: `none`, `emit`, "
            "`edit`, or `both`), "
            "`skill_origin` (`canonical` or `custom`), `github_guidance` (whether the run got "
            "the GitHub evidence section), and `business_knowledge_maintained` (whether the run got "
            "the business-knowledge section: the product flag is on and the team's knowledge base "
            "looks maintained) — the provenance set that says which instructions the run "
            "actually got, so runs are only compared against runs of the same shape. Present only "
            "when the run departed from a default: `model`, `runtime_adapter`, and "
            "`reasoning_effort` (routing overrode the agent-server default), `network_access` "
            "(`full` when the scout's config lifted the trusted-domain network restriction for "
            "this run), `write_scopes` (the extra write access the run's token carried, when the "
            "scout was granted any), `report_actions` (the report actions the run could start, when the "
            "scout was granted any), `report_action_starts` (each report action the run started, with "
            "`at`, `report_id`, and `action`), and `triggered_by` (`manual` or `workflow` when the run was fired off-schedule; "
            "absent means the run came from the coordinator's schedule). The nested `derived` object is the harness's "
            "own map of boolean run dimensions, computed server-side at finalize: `has_emit_report`, "
            "`has_edit_report`, `has_self_improvement`, `has_chart`, `has_self_validation`, "
            "`has_structured_output`, and `has_not_in_use_closeout` (the run wrote a `not-in-use:` "
            "scratchpad entry and produced no report, finding, or structured output). Use "
            "`derived` to answer 'what kind of run was this?' instead of parsing the `summary` prose. "
            "Note the flags describe the reports the run authored as they stand now, so charts "
            "attached to someone else's report via an edit are not counted. A missing `derived` "
            "object is unknown, not all-false: the run predates the field, never finalized, or its "
            "stamp failed."
        ),
    )

    @extend_schema_field(OpenApiTypes.STR)
    def get_summary_lead(self, obj: dict[str, Any]) -> str:
        return run_summary_lead(obj.get("summary"))


class SignalScoutRunDetailSerializer(SignalScoutRunSummarySerializer):
    """Full `SignalScoutRun` projection used by `get-run`. Same shape as the summary
    minus `summary_lead`, which only shortens a list row; kept distinct so future detail-only
    extensions (linked Signal rows, LLMA token-cost join) can land here without bloating the
    list response."""

    summary_lead = None  # type: ignore[assignment]


class SignalScoutEmissionSerializer(serializers.ModelSerializer):
    """One finding a scout run emitted to the inbox — the persisted, queryable record of
    *what* the run surfaced, returned by `scout-runs-emissions-list`. The emitted text
    lives in `description`; `source_id` is the join key (`run:<run_id>:finding:<finding_id>`)
    back into the underlying signal store."""

    run_id = serializers.CharField(
        source="scout_run_id",
        help_text="UUID of the `SignalScoutRun` that emitted this finding.",
    )
    finding_id = serializers.CharField(
        help_text="Stable id the finding was emitted under; matches an entry in the run's `emitted_finding_ids`.",
    )
    description = serializers.CharField(
        help_text="The emitted finding prose — the signal's `description` as surfaced to the inbox.",
    )
    severity = serializers.ChoiceField(
        choices=[(p.value, p.value) for p in Priority],
        allow_null=True,
        help_text="Optional severity tag — one of P0, P1, P2, P3, P4 — or null if the run didn't set one.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(),
        help_text="Slug tags the scout attached to this finding (lowercase kebab-case, e.g. `cost-spike`). Empty list when the run set none.",
    )
    source_id = serializers.CharField(
        help_text="Deterministic `run:<run_id>:finding:<finding_id>` — the join key into the underlying signal store.",
    )
    emitted_at = serializers.DateTimeField(help_text="ISO-8601 timestamp the finding was emitted.")

    class Meta:
        model = SignalScoutEmission
        fields = [
            "id",
            "run_id",
            "finding_id",
            "description",
            "severity",
            "tags",
            "source_id",
            "emitted_at",
        ]
        read_only_fields = fields


class LinkedSignalReportSerializer(serializers.Serializer):
    """Minimal inbox `SignalReport` projection for the scout reverse lookup — just enough
    for the scout UI to render a clickable chip and deep-link into the inbox, which loads
    the full report itself."""

    id = serializers.UUIDField(help_text="UUID of the linked `SignalReport`.")
    title = serializers.CharField(
        allow_null=True,
        help_text="LLM-generated report title, or null if the report hasn't been summarised yet.",
    )
    status = serializers.CharField(help_text="Current report status (e.g. `potential`, `ready`, `resolved`).")


class ScoutEmissionReportLinkSerializer(serializers.Serializer):
    """One finding the run emitted, paired with the inbox report (if any) its signal grouped into.

    Best-effort reverse of the report -> signals link: `report` is null when the finding hasn't
    grouped into a report yet, was de-duplicated away, or its signal was deleted."""

    finding_id = serializers.CharField(help_text="Stable id the finding was emitted under.")
    source_id = serializers.CharField(
        help_text="Deterministic `run:<run_id>:finding:<finding_id>` join key into the signal store.",
    )
    report = LinkedSignalReportSerializer(
        allow_null=True,
        help_text="The inbox report this finding linked to, or null if none could be resolved.",
    )


# Upper bound on run ids accepted by the batched emissions / emission-reports endpoints. The findings
# UI caps its window at 120 emitted runs (`MAX_FLEET_EMITTED_RUNS`); this sits above that with headroom
# and bounds a pathological request rather than coupling tightly to the client cap.
SCOUT_RUNS_BATCH_LIMIT = 200


class ScoutRunIdsBatchRequestSerializer(serializers.Serializer):
    """Request body for the batched emissions / emission-reports lookups: the set of run UUIDs to
    resolve in one call. Collapses the findings UI's old per-run fan-out (one request — and for the
    reports lookup, one ClickHouse round-trip — per emitted run) into a single request."""

    run_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=SCOUT_RUNS_BATCH_LIMIT,
        help_text=(
            "UUIDs of the `SignalScoutRun` rows to resolve in one batch. Run ids belonging to another "
            "team are silently ignored (they contribute no rows) rather than failing the whole request. "
            f"Capped at {SCOUT_RUNS_BATCH_LIMIT} ids per call."
        ),
    )


class RecentEmissionsQuerySerializer(serializers.Serializer):
    """Query parameters for `recent-emissions` — recent findings across every run on the team.

    The cross-run counterpart to the per-run `emissions` action: instead of resolving a list of
    run ids first, ask for the team's recent emitted findings directly, newest-first, optionally
    scoped to one scout or a time window. Pure Postgres — no ClickHouse round-trip.
    """

    date_from = serializers.DateTimeField(
        required=False,
        help_text="ISO-8601 inclusive lower bound on `emitted_at`. Omit to skip the lower bound.",
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text=(
            "ISO-8601 exclusive upper bound on `emitted_at`. Pass to walk back past the result "
            "cap on subsequent calls (cursor-style: set to the `emitted_at` of the oldest emission "
            "from the prior page)."
        ),
    )
    skill_name = serializers.CharField(
        required=False,
        help_text=(
            "Exact-match filter on the emitting scout's skill (e.g. `signals-scout-errors`). Narrows "
            "to findings one specialist surfaced; omit to span every scout on the team."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=200,
        help_text="Max rows to return (default 50, hard cap 200).",
    )


# --- Structured outputs ----------------------------------------------------


@extend_schema_field(OpenApiTypes.OBJECT)
class StructuredOutputPayloadField(serializers.JSONField):
    """One structured record as a JSON object. Its real shape is the scout config's
    `structured_output_schema`, which is per-team data — so the OpenAPI type stays a
    generic object rather than a fixed schema."""


class StructuredOutputRecordSerializer(serializers.Serializer):
    """One record submitted through `scout-record-output`."""

    payload = StructuredOutputPayloadField(
        help_text=(
            "The record itself, as a JSON object. Must validate against the scout config's "
            "`structured_output_schema` (shown in the run prompt); any invalid record fails the whole "
            "call with nothing written."
        ),
    )
    subject = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=MAX_SUBJECT_LENGTH,
        help_text=(
            "Optional key naming what this record is about — a report id, URL, account key — so "
            "per-entity lookups don't need to parse `payload`. Omit for a run-level record."
        ),
    )


class RecordStructuredOutputRequestSerializer(serializers.Serializer):
    """Request body for `scout-record-output`: a batch of schema-validated records."""

    records = serializers.ListField(
        child=StructuredOutputRecordSerializer(),
        allow_empty=False,
        # `allow_empty` alone doesn't reach the OpenAPI schema; `min_length` emits `minItems: 1`
        # so generated MCP/Zod clients can't construct an empty batch the API would 400.
        min_length=1,
        max_length=MAX_RECORDS_PER_CALL,
        help_text=(
            "Records to record, each validated against the scout config's `structured_output_schema`. "
            "All-or-nothing: if any record fails validation, nothing is written and the error names the "
            f"failing records. Capped at {MAX_RECORDS_PER_CALL} per call; batch per-entity judgments "
            "rather than calling once per record."
        ),
    )


class RecordStructuredOutputResponseSerializer(serializers.Serializer):
    """Outcome of an accepted `scout-record-output` call."""

    recorded_count = serializers.IntegerField(help_text="How many records were recorded (all of them, or none).")
    record_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text=(
            "Deterministic event ids of the recorded `$scout_structured_output` events, in submission "
            "order. Stable across a resubmission of the identical batch, which is what makes retrying "
            "a failed delivery safe."
        ),
    )


class SendScoutMessageRequestSerializer(serializers.Serializer):
    """Request body for `scout-send-message`: one message on an owner-set route."""

    route = serializers.CharField(
        max_length=MAX_ROUTE_KEY_LENGTH,
        help_text=(
            "Key of the route to send on, from the scout config's `output_destinations.messages`. The route "
            "decides who receives the message; the scout never names a recipient."
        ),
    )
    report_id = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=64,
        help_text=(
            "Id of the report this message is about. Required unless the scout is on a dry run. The report "
            "must belong to this project and must have been written or edited by this run."
        ),
    )
    title = serializers.CharField(
        max_length=MAX_MESSAGE_TITLE_LENGTH,
        trim_whitespace=True,
        help_text=f"Short plain-text title. At most {MAX_MESSAGE_TITLE_LENGTH} characters.",
    )
    body = serializers.CharField(
        max_length=MAX_MESSAGE_BODY_LENGTH,
        trim_whitespace=True,
        help_text=(
            f"Markdown body with the links the reader needs. At most {MAX_MESSAGE_BODY_LENGTH} characters. A link "
            "whose label looks like an address on another host is shown as the bare URL."
        ),
    )
    dedupe_key = serializers.CharField(
        max_length=MAX_DEDUPE_KEY_LENGTH,
        trim_whitespace=True,
        help_text=(
            "Stable id for the subject of the message, for example `pr-12345`. A message whose route and key were "
            "sent in the last 30 days is refused as a duplicate. A second call in the same run with the same route "
            "and key replaces the queued message."
        ),
    )


class SendScoutMessageResponseSerializer(serializers.Serializer):
    """Outcome of a `scout-send-message` call."""

    outcome = serializers.ChoiceField(
        choices=SendMessageOutcome.choices,
        help_text=(
            "`queued`: saved and sent when the run ends. `replaced`: this run already queued a message on this "
            "route and key, and it now holds this content. `duplicate`: the route and key were sent in the last "
            "30 days, so nothing was queued. `over_cap`: the scout reached its message limit, so nothing was "
            "queued. `dry_run`: recorded for review and never sent."
        ),
    )
    message_id = serializers.UUIDField(
        allow_null=True, help_text="Id of the queued message, or null when nothing was queued."
    )
    recent_dedupe_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="On `duplicate`: the keys recently sent on this route, newest first. Empty otherwise.",
    )


class ScoutMessagesQuerySerializer(serializers.Serializer):
    """Query parameters for `scout-messages-list`."""

    skill_name = serializers.CharField(
        required=False, max_length=200, help_text="Return only the messages of this scout, by its skill name."
    )
    route = serializers.CharField(
        required=False,
        max_length=MAX_ROUTE_KEY_LENGTH,
        help_text="Return only the messages on this route key, from the scout config's `output_destinations.messages`.",
    )
    status = serializers.ChoiceField(
        required=False,
        choices=SignalScoutMessage.Status.choices,
        help_text=(
            "Return only the messages with this status. `queued`: waiting for its run to end. `sent`: posted. "
            "`dry_run`: recorded by a scout with `emit` off and never posted. `dropped`: not sent; see `drop_reason`."
        ),
    )
    run_id = serializers.UUIDField(required=False, help_text="Return only the messages of this scout run.")
    report_id = serializers.UUIDField(required=False, help_text="Return only the messages about this report.")
    date_from = serializers.DateTimeField(
        required=False, help_text="ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound."
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text=(
            "ISO-8601 exclusive upper bound on `created_at`. Pass the `created_at` of the oldest message from the "
            "prior page to walk back past the result cap."
        ),
    )
    text = serializers.CharField(
        required=False,
        max_length=200,
        help_text=(
            "Return only the messages whose title or body contains this text, case-insensitively. Refused with a "
            "403 when the caller cannot read inbox reports."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_MESSAGES_LIST_LIMIT,
        help_text=f"Max messages to return (default 50, hard cap {MAX_MESSAGES_LIST_LIMIT}).",
    )


class ScoutMessageDeliverySerializer(serializers.Serializer):
    """One Slack recipient of a sent scout message."""

    target_type = serializers.ChoiceField(
        choices=SignalScoutMessageDelivery.TargetType.choices,
        help_text="`slack_dm` for a direct message to a member, `slack_channel` for a channel post.",
    )
    target_id = serializers.CharField(help_text="The Slack member or channel id the message was sent to.")
    status = serializers.ChoiceField(
        choices=SignalScoutMessageDelivery.Status.choices,
        help_text="`pending`: waiting for the delivery task. `sent`: posted. `failed`: the post failed for good.",
    )
    error_code = serializers.CharField(
        allow_null=True, help_text="Why the post failed, for example a Slack error code. Null unless `failed`."
    )
    updated_at = serializers.DateTimeField(help_text="When the delivery last changed status.")


class ScoutMessageSerializer(serializers.Serializer):
    """A `SignalScoutMessage` with its deliveries, as `scout-messages-list` returns it."""

    message_id = serializers.UUIDField(help_text="Id of the message.")
    run_id = serializers.UUIDField(help_text="Id of the scout run that asked to send it.")
    skill_name = serializers.CharField(help_text="Skill name of the scout that asked to send it.")
    report_id = serializers.UUIDField(
        allow_null=True, help_text="Id of the report the message is about. Null on a dry run, which writes no report."
    )
    route = serializers.CharField(help_text="Key of the route the message was sent on.")
    dedupe_key = serializers.CharField(
        allow_null=True,
        help_text=(
            "The scout's stable id for the subject of the message. Null when the caller cannot read inbox reports, "
            "since the scout writes it and it can name the report's subject."
        ),
    )
    title = serializers.CharField(
        allow_null=True,
        help_text="Plain-text title. Null when the caller cannot read inbox reports, since it describes a report.",
    )
    body = serializers.CharField(
        allow_null=True,
        help_text="Markdown body. Null when the caller cannot read inbox reports, since it describes a report.",
    )
    status = serializers.ChoiceField(
        choices=SignalScoutMessage.Status.choices,
        help_text=(
            "`queued`: waiting for its run to end. `sent`: posted. `dry_run`: recorded by a scout with `emit` off "
            "and never posted. `dropped`: not sent; see `drop_reason`."
        ),
    )
    drop_reason = serializers.ChoiceField(
        choices=SignalScoutMessage.DropReason.choices,
        allow_null=True,
        help_text=(
            "Why a `dropped` message was not sent. `flag_off`: messaging was turned off. `emit_off`: the owner "
            "turned `emit` off after it was queued. `route_removed`: the route is gone. `report_missing` / "
            "`report_hidden`: the report is gone or not shown in the inbox. `no_slack_integration`: the Slack "
            "integration is gone. `duplicate`: another run sent the same route and key. `expired`: left queued too "
            "long. `over_cap`: the scout's cap was spent at send time. Null otherwise."
        ),
    )
    created_at = serializers.DateTimeField(help_text="When the scout asked to send the message.")
    sent_at = serializers.DateTimeField(allow_null=True, help_text="When the message was sent. Null unless `sent`.")
    deliveries = ScoutMessageDeliverySerializer(
        many=True, help_text="One entry per Slack recipient of a sent message. Empty for any other status."
    )

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data = super().to_representation(instance)
        if not self.context.get("may_read_reports", False):
            data["title"] = None
            data["body"] = None
            data["dedupe_key"] = None
        return data


class LighthouseAuditRequestSerializer(serializers.Serializer):
    """Request body for `scout-lighthouse-audit`: one page, one device profile."""

    url = serializers.URLField(
        max_length=2000,
        help_text=(
            "The page to audit. Must be an https url on an allowed host — public PostHog pages only. "
            "Pages behind a login cannot be audited: the browser signs in to nothing, so it would "
            "measure the login screen and report its numbers as the page's. A url that redirects off the "
            "allowed hosts is rejected for the same reason."
        ),
    )
    form_factor = serializers.ChoiceField(
        choices=[(value, value) for value in FORM_FACTORS],
        default=DEFAULT_FORM_FACTOR,
        help_text=(
            "Which device profile to emulate. Desktop and mobile produce different numbers, so audit "
            "the one whose field data you are explaining."
        ),
    )


class LcpElementSerializer(serializers.Serializer):
    """The element the browser chose as the Largest Contentful Paint."""

    selector = serializers.CharField(allow_null=True, help_text="CSS selector for the element.")
    snippet = serializers.CharField(allow_null=True, help_text="The element's opening tag, truncated by Lighthouse.")
    node_label = serializers.CharField(allow_null=True, help_text="Human-readable label, usually the alt or text.")


class LcpPhaseSerializer(serializers.Serializer):
    """One phase of the LCP timeline, which is where the time actually went."""

    phase = serializers.CharField(
        help_text=(
            "Lighthouse's own label for this subpart of the LCP, e.g. 'Time to first byte' or "
            "'Element render delay'. Passed through verbatim, so the exact wording follows the "
            "Lighthouse version."
        )
    )
    timing_ms = serializers.FloatField(allow_null=True, help_text="Milliseconds spent in this phase.")
    percent = serializers.CharField(
        allow_null=True,
        help_text="This subpart's share of the total LCP, e.g. '62%'.",
    )


class AuditOpportunitySerializer(serializers.Serializer):
    """A failing check or a savings estimate from the audit."""

    audit_id = serializers.CharField(help_text="Lighthouse audit id, for example `prioritize-lcp-image`.")
    title = serializers.CharField(help_text="Lighthouse's own title for the check.")
    savings_ms = serializers.FloatField(
        allow_null=True,
        help_text="Estimated milliseconds this would save. Null for a pass/fail check with no estimate.",
    )


class LighthouseAuditResponseSerializer(serializers.Serializer):
    """The audit, reduced to what a web vitals finding cites.

    The full Lighthouse report runs to a few hundred KB of detail no finding ever quotes, so the
    response carries the metrics, the LCP element and its phase breakdown, and the ranked
    opportunities, and drops the rest.
    """

    requested_url = serializers.CharField(help_text="The url that was audited.")
    final_url = serializers.CharField(allow_null=True, help_text="Where the browser ended up after redirects.")
    form_factor = serializers.CharField(help_text="The device profile the audit emulated.")
    lighthouse_version = serializers.CharField(
        allow_null=True,
        help_text=(
            "The Lighthouse version that produced this report. Audit ids move between major "
            "versions, so cite it when an expected field came back empty."
        ),
    )
    performance_score = serializers.IntegerField(
        allow_null=True, help_text="Lighthouse performance score out of 100 for this run."
    )
    metrics = serializers.DictField(
        child=serializers.FloatField(),
        help_text=(
            "Lab metrics from this run: `lcp_ms`, `fcp_ms`, `cls`, `tbt_ms`, `speed_index_ms`, `tti_ms`. "
            "One throttled cold load, not a p75 over real users — use it to explain a field finding, "
            "never to replace one."
        ),
    )
    lcp_element = LcpElementSerializer(
        allow_null=True,
        help_text="The element the browser chose as the LCP, or null when Lighthouse could not name one.",
    )
    lcp_phases = LcpPhaseSerializer(
        many=True, help_text="Where the LCP time went, phase by phase. Empty when the report omits the breakdown."
    )
    lcp_checks_failed = AuditOpportunitySerializer(
        many=True, help_text="LCP-specific checks this page failed, such as an unprioritized or lazy-loaded hero image."
    )
    opportunities = AuditOpportunitySerializer(
        many=True, help_text="Ranked savings estimates across the whole page, largest first."
    )
    audits_remaining = serializers.IntegerField(
        help_text=f"How many audits this run may still spend. Each run gets {MAX_AUDITS_PER_RUN}."
    )


class SubmitMonitoringResultRequestSerializer(serializers.Serializer):
    evidence_status = serializers.ChoiceField(
        choices=SignalReportMonitoringResult.EvidenceStatus.choices,
        help_text="Whether the fixed-window evidence is sufficient, insufficient, unsupported, or errored.",
    )
    evidence_reason = serializers.CharField(
        min_length=1,
        max_length=2000,
        help_text="Explain why the evidence supports this qualification. Must not be blank.",
    )
    expectation_matches = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the authored expectation holds: a boolean for sufficient evidence, null for unsupported or errored evidence.",
    )
    explanation = serializers.CharField(
        min_length=1,
        max_length=16000,
        help_text="Explain the conclusion using evidence from the assignment's fixed window.",
    )
    evidence_refs = serializers.ListField(
        child=serializers.CharField(min_length=1),
        max_length=50,
        help_text="Evidence references supporting the conclusion, or an empty list when none are available.",
    )

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        try:
            MonitoringScoutResult.model_validate(self.initial_data)
        except PydanticValidationError as error:
            details: dict[str, list[str]] = {}
            for issue in error.errors(include_url=False):
                field = str(issue["loc"][0]) if issue["loc"] else "non_field_errors"
                details.setdefault(field, []).append(issue["msg"])
            raise serializers.ValidationError(details) from error
        return attrs


class SubmitMonitoringResultResponseSerializer(serializers.Serializer):
    accepted = serializers.BooleanField(help_text="True when the result is stored, including an identical retry.")
    result_id = serializers.UUIDField(help_text="The immutable Monitoring result's identifier.")
    outcome = serializers.ChoiceField(
        choices=SignalReportCheck.Outcome.choices,
        help_text="The recorded verdict; this does not change the report's status.",
    )


class RecordCheckResultRequestSerializer(serializers.Serializer):
    """Request body for `scout-check-record-result`: the verdict on one dispatched report check."""

    check_id = serializers.UUIDField(help_text="The check this run was dispatched to answer, as given in the run note.")
    outcome = serializers.ChoiceField(
        choices=SignalReportCheck.Outcome.choices,
        help_text=(
            "`passed` when the evidence meets the check's stated bar and the expectation holds, `failed` when "
            "the evidence meets the bar and the expectation does not hold. `inconclusive` when your tools "
            "worked but the evidence cannot settle the question; give a `reason`. `errored` only when a tool, "
            "query, or model call failed. Reserve `failed` for a conclusion, not a suspicion."
        ),
    )
    reason = serializers.ChoiceField(
        choices=SignalReportCheck.InconclusiveReason.choices,
        required=False,
        allow_null=True,
        help_text=(
            "Required with `inconclusive`, and refused with any other outcome. `awaiting_data`: the data can "
            "still arrive (a rollout lag, a soak not complete, too few samples so far). `unmeasurable`: the data "
            "the check needs is not captured. `needs_manual_verification`: only a person or another environment "
            "can verify it. `no_fix_to_measure`: nothing was changed to fix the claim, so no window after a fix "
            "exists. A report resolved without a pull request still has a window that starts when it resolved."
        ),
    )
    explanation = serializers.CharField(
        max_length=MAX_CHECK_EXPLANATION_LENGTH,
        help_text=(
            "One or two sentences on what you looked at and what it showed. This is what a person reads on "
            "the report, so write it for them, with the numbers or entities you checked."
        ),
    )
    observed_value = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="The number you measured, when the check came down to one. Leave it out otherwise.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        is_inconclusive = attrs["outcome"] == SignalReportCheck.Outcome.INCONCLUSIVE
        if is_inconclusive and not attrs.get("reason"):
            raise serializers.ValidationError({"reason": "An `inconclusive` outcome needs a reason."})
        if not is_inconclusive and attrs.get("reason"):
            raise serializers.ValidationError({"reason": "Only an `inconclusive` outcome takes a reason."})
        return attrs


class RecordCheckResultResponseSerializer(serializers.Serializer):
    """Outcome of an accepted `scout-check-record-result` call."""

    check_id = serializers.UUIDField(help_text="The check that was closed.")
    outcome = serializers.CharField(help_text="The verdict that was recorded.")
    check_status = serializers.CharField(
        help_text=(
            "The check's status after the verdict. `active` means a recurring check re-armed for its next "
            "run; anything else is terminal."
        )
    )
    runs_remaining = serializers.IntegerField(help_text="Evaluations the check still owes after this one.")


class CreateReportCheckRequestSerializer(SignalReportCheckWriteSerializer):
    """Request body for `scout-report-check-create`: one forward-looking check on a report.

    The REST body plus the report it attaches to. Subclassed rather than restated so the schedule
    bounds a scout writes under are the ones the endpoint enforces, with no second copy to drift.
    """

    report_id = serializers.UUIDField(help_text="The report the check attaches to.")


class CancelReportCheckRequestSerializer(serializers.Serializer):
    """Request body for `scout-report-check-cancel`."""

    check_id = serializers.UUIDField(help_text="The check to stop. Its recorded results stay on the report.")


class ListReportChecksQuerySerializer(serializers.Serializer):
    """Query for `scout-report-check-list`."""

    report_id = serializers.UUIDField(help_text="The report whose checks to list.")


class ScoutCheckSummarySerializer(serializers.Serializer):
    """One check as a scout run reads it back."""

    check_id = serializers.UUIDField(help_text="The check.")
    report_id = serializers.UUIDField(help_text="The report it is attached to.")
    title = serializers.CharField(help_text="The expectation the check states.")
    kind = serializers.CharField(help_text="`metric_threshold` (the coordinator measures it) or `agent` (a run does).")
    status = serializers.CharField(
        help_text=(
            "`pending` while the check waits for the report to resolve, `active` while it still runs; "
            "every other value is terminal."
        )
    )
    next_run_at = serializers.DateTimeField(help_text="When the check next runs. Provisional while it is `pending`.")
    last_outcome = serializers.CharField(
        allow_null=True, help_text="Verdict of the most recent run; null before the first."
    )
    last_outcome_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why the most recent run was `inconclusive`: `awaiting_data`, `unmeasurable`, "
            "`needs_manual_verification`, or `no_fix_to_measure`. Null on any other outcome."
        ),
    )
    run_state = serializers.CharField(
        help_text=(
            "Where the check is in its run cycle. `waiting_on_report`: pending, no fix to measure yet. "
            "`paused`: active, but its report is suppressed or its horizon passed, so nothing runs it. "
            "`scheduled`: active, not due yet. `due`: due now, so a run on the check's scout may record the verdict. "
            "`queued`: a run was dispatched and has not started. `running`: the dispatched run started and has "
            "time left. `stale`: the dispatched run recorded nothing in its window, so the coordinator dispatches "
            "again. Any other value is the terminal status."
        )
    )
    waiting_on_run = serializers.BooleanField(
        help_text="True while an `agent` check waits on a dispatched run to record its verdict."
    )
    dispatched_run_id = serializers.UUIDField(
        allow_null=True,
        help_text="The scout run the coordinator dispatched for the check, once it started. Null while queued.",
    )
    dispatched_at = serializers.DateTimeField(
        allow_null=True, help_text="When the coordinator last dispatched a run for the check. Null when no run waits."
    )


class FleetFindingsSummarySerializer(serializers.Serializer):
    """Fleet-wide tally of recent scout output — legacy `emit_signal` findings plus reports
    authored/edited via the report channel. Backs the "Scout findings" callout so it renders
    from one cheap query instead of the client walking the whole paginated runs window."""

    count = serializers.IntegerField(
        help_text=(
            "Total findings the fleet emitted in the window — the sum of each run's "
            "`emitted_count`, over the most recent 120 runs that produced output."
        )
    )
    scout_count = serializers.IntegerField(
        help_text=(
            "Number of distinct scouts (skills) that produced output in the window — emitted a "
            "finding, or authored/edited an inbox report that survives the 50-report cap (a "
            "report-only scout whose touched reports all fell outside the cap is not counted, "
            "matching the findings page's scout filter)."
        )
    )
    authored_report_count = serializers.IntegerField(
        help_text=(
            "Number of distinct inbox reports scouts authored via `emit_report`, deduped across runs, "
            "over the same most-recent-120-output-runs set as `count`, capped to the 50 most recently "
            "touched reports (the same slice the findings page lists)."
        )
    )
    edited_report_count = serializers.IntegerField(
        help_text=(
            "Number of distinct inbox reports scouts edited via `edit_report`, deduped across runs, "
            "over the same most-recent-120-output-runs set as `count`, capped to the 50 most recently "
            "touched reports (the same slice the findings page lists) and excluding reports also "
            "authored within that set (authoring supersedes an edit; a report whose authoring run "
            "falls outside the cap counts as edited)."
        )
    )
    run_count = serializers.IntegerField(
        help_text=(
            "Number of scout runs created in the window, whether or not they produced output. "
            "Unlike the report tallies it is not capped, so it is the fleet's activity over the "
            "same span the output counts describe."
        )
    )
    latest_at = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "ISO-8601 timestamp of the most recent output run (TaskRun completion, falling back "
            "to run creation), or null when nothing was produced in the window."
        ),
    )


class FleetFindingsSummaryQuerySerializer(serializers.Serializer):
    """Query parameters for the `findings/summary` action."""

    window_hours = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_FINDINGS_WINDOW_HOURS,
        help_text=(
            f"Lookback window in hours over runs' `created_at` "
            f"(default {DEFAULT_FINDINGS_WINDOW_HOURS}, hard cap {MAX_FINDINGS_WINDOW_HOURS})."
        ),
    )


class ScoutFleetSyncQuerySerializer(serializers.Serializer):
    """Query parameters for the `sync` action."""

    surface = serializers.ChoiceField(
        choices=SYNC_SURFACES,
        required=False,
        help_text=(
            "Which surface asked for the materialization, recorded on the "
            "`signals_scout_fleet_synced` analytics event so a fleet a person's tab-open "
            "delivered is separable from one the coordinator was going to deliver anyway. "
            "The onboarding surface creates new configs disabled until the user activates them. "
            "Omitted means unknown."
        ),
    )


class RecentRunsPerScoutQuerySerializer(serializers.Serializer):
    """Query parameters for the `recent-per-scout` action."""

    skill_name = serializers.CharField(
        required=False,
        max_length=255,
        help_text=(
            "Return only this scout's runs. Omit to cover every configured scout. A single-scout "
            "page passes it so it does not wait on the probes of the rest of the fleet."
        ),
    )
    per_scout_limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_RUNS_PER_SCOUT,
        help_text=(
            f"How many of each scout's most recent runs to return (default {DEFAULT_RUNS_PER_SCOUT}, "
            f"hard cap {MAX_RUNS_PER_SCOUT}). The count is per scout, so a scout's history depth "
            f"does not depend on how often the rest of the fleet runs."
        ),
    )
    max_age_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS,
        help_text=(
            f"Floor for the staleness guard on `created_at`, in days (default "
            f"{DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS}, hard cap {MAX_RUNS_PER_SCOUT_MAX_AGE_DAYS}). "
            f"Runs older than the guard are excluded even when a scout has fewer than "
            f"`per_scout_limit` newer ones, so a scout that stopped running doesn't report its last "
            f"runs as current. Each scout's own cadence extends its guard to cover "
            f"{STALENESS_INTERVAL_MULTIPLE} runs' worth of its schedule, so a slow scout on a "
            f"monthly cron or a 30-day interval keeps its history."
        ),
    )


class SearchRecentRunsQuerySerializer(serializers.Serializer):
    """Query parameters for `search-recent-runs`."""

    date_from = serializers.DateTimeField(
        required=False,
        help_text="ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound.",
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text=(
            "ISO-8601 exclusive upper bound on `created_at`. Pass to walk back past the result "
            "cap on subsequent calls (cursor-style: set to the `created_at` of the oldest run "
            "from the prior page, and `before_id` to its `run_id`)."
        ),
    )
    before_id = serializers.UUIDField(
        required=False,
        help_text=(
            "The `run_id` of the oldest run from the prior page. Requires `date_to`. With it, runs created "
            "at exactly `date_to` are kept when their id sorts below this one, so runs that share a "
            "timestamp at a page boundary are not skipped."
        ),
    )
    text = serializers.CharField(
        required=False,
        help_text="Case-insensitive substring match on the scout's end-of-run `summary`. Omit to skip the filter.",
    )
    emitted = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=(
            "Filter by output. `true` returns only runs that emitted at least one finding, authored a report, "
            "or edited a report; `false` returns only runs that did none of those. Omit for both."
        ),
    )
    touched_report = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=(
            "`true` returns only runs that authored or edited an inbox report; `false` returns only runs that "
            "did neither. Omit for both."
        ),
    )
    status = serializers.ChoiceField(
        required=False,
        choices=RunStatusFilter.choices,
        help_text=(
            "Keep runs in one state: `completed`, `failed` (failed or cancelled), `running`, or `queued` "
            "(queued or not started). Omit for every state."
        ),
    )
    skill_name = serializers.CharField(
        required=False,
        help_text=(
            "Exact-match filter on the scout skill (e.g. `signals-scout-errors`). Narrows the run "
            "dump to a single scout — the primary scoping path when a specialist dedupes against "
            "its own past runs. Omit to span every scout on the team."
        ),
    )
    skill_version = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Exact-match filter on the skill version. Pair with `skill_name` to pin one version; omit for all.",
    )
    exclude_skill_name = serializers.CharField(
        required=False,
        help_text=(
            "Leave out the runs of this scout skill (e.g. your own `skill_name`), before `limit` applies. "
            "Use it on a fleet-wide `text` search, so your own runs don't fill the page."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=100,
        help_text="Max rows to return (default 20, hard cap 100).",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("before_id") is not None and attrs.get("date_to") is None:
            raise serializers.ValidationError({"before_id": "Pass `date_to` with `before_id`."})
        return attrs


# --- Memory ---------------------------------------------------------------


class ScratchpadRevisionSerializer(serializers.Serializer):
    """The state a scratchpad entry held before one write replaced or deleted it."""

    content = serializers.CharField(help_text="The entry's content before the change.")
    expires_at = serializers.CharField(
        allow_null=True, help_text="The entry's ISO-8601 expiry before the change, or null if it was durable."
    )
    change = serializers.ChoiceField(
        choices=SignalScratchpadRevision.Change.choices,
        help_text=(
            "`overwrite` when a `remember` or the daily report-pointer sweep replaced this state, "
            "`forget` when a delete removed it."
        ),
    )
    changed_at = serializers.CharField(help_text="ISO-8601 time of the change.")
    changed_by_run_id = serializers.CharField(
        allow_null=True, help_text="Scout run that made the change, or null when a pipeline stage or a person did."
    )
    changed_by_skill = serializers.CharField(
        allow_null=True,
        help_text=(
            "Who made the change: the skill name of the scout run, the report-pipeline stage "
            "(`pipeline:report-research`, `pipeline:implementation`), or `system:report-pointer-sweep` when the "
            "daily sweep expired a `report:` pointer to a deleted report. Null when a person deleted the entry."
        ),
    )
    changed_by_run_url = serializers.CharField(
        allow_null=True, help_text="Relative Tasks UI deep-link to the run that made the change, or null."
    )


class ScratchpadRevivedExpirySerializer(serializers.Serializer):
    """The expiry a `remember` overruled when it wrote onto an expired entry."""

    expires_at = serializers.CharField(help_text="ISO-8601 expiry the entry had before this write replaced it.")
    set_by_skill = serializers.CharField(
        allow_null=True,
        help_text=(
            "Who set that expiry: a scout skill name, a `pipeline:*` stage, or `system:report-pointer-sweep`. "
            "Null when the entry was created with the expiry or no saved version shows who set it."
        ),
    )
    set_at = serializers.CharField(allow_null=True, help_text="ISO-8601 time the expiry was set, or null.")


class ScratchpadEntrySerializer(serializers.Serializer):
    """`SignalScratchpad` projection used by `search-memory` and `remember`."""

    key = serializers.CharField(help_text="Agent-chosen semantic key, unique per team.")
    content = serializers.CharField(
        allow_blank=True,
        help_text=(
            "Prose content for prompt injection. Blank when the search projected it out "
            "(`keys_only=true`); truncated to a preview when `content_max_chars` was set, and starting at "
            "`content_offset` when one was passed."
        ),
    )
    content_total_length = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="Length of the whole entry body in characters, on a search that returns bodies. Null otherwise.",
    )
    content_next_offset = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text=(
            "Where the rest of the body starts, in characters, when `content` stops before its end. Pass it as "
            "`content_offset` with the same `key` to read on. Null when `content` reaches the end of the body."
        ),
    )
    created_at = serializers.CharField(allow_null=True, help_text="ISO-8601 creation timestamp.")
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-write timestamp.")
    expires_at = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="ISO-8601 expiry, or null for a durable memory that stays until it's forgotten.",
    )
    created_by_run_id = serializers.CharField(
        allow_null=True,
        help_text="Scout run that wrote this entry, or null when a report-pipeline stage or a human wrote it.",
    )
    created_by_skill = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Who created this entry: the canonical skill name of the scout that wrote it "
            "(e.g. `signals-scout-apm`), or the report-pipeline stage that did "
            "(`pipeline:report-research`, `pipeline:implementation`). Null if human-authored."
        ),
    )
    created_by_run_url = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="Relative Tasks UI deep-link to the run that created this entry, or null if the run linkage isn't captured.",
    )
    revisions = ScratchpadRevisionSerializer(
        many=True,
        allow_null=True,
        required=False,
        help_text=(
            "Earlier versions of this entry, newest first, when the search set `include_revisions`; null otherwise. "
            "For a key that was deleted, the entry has blank `content` and null `created_at`, and the newest "
            "revision is the deleted state."
        ),
    )
    expired = serializers.BooleanField(
        required=False,
        help_text=(
            "True when an exact `key` search found the entry but its `expires_at` has passed. `content` is blank. "
            "Another writer or a time limit retired the entry on purpose, so read it with `include_expired=true` "
            "and weigh why before you rebuild it. The body stays readable until the janitor deletes the entry."
        ),
    )
    last_changed_by_skill = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Exact `key` searches only. Who last changed the entry after its creator wrote it: a scout skill name, "
            "a `pipeline:*` stage, or `system:report-pointer-sweep`. When `expired` is true, it names who set the "
            "expiry. Null when no saved version shows a writer, and on every other search."
        ),
    )
    last_changed_at = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Exact `key` searches only. ISO-8601 time of the change `last_changed_by_skill` describes, or null when "
            "no saved version records one."
        ),
    )
    revived_expiry = ScratchpadRevivedExpirySerializer(
        allow_null=True,
        required=False,
        help_text=(
            "Set on a `remember` response when the write landed on an entry whose `expires_at` had passed. The write "
            "succeeded and replaced that expiry. Null otherwise."
        ),
    )


# pg_trgm pads a word where a literal separator bounds it, so `ai_` still yields the trigram "AI ".
TRIGRAM_INDEXABLE_TEXT = re.compile(r"[^\W_]{3}|(?<=[\W_])[^\W_]{2}|[^\W_]{2}(?=[\W_])")


class SearchMemoryQuerySerializer(serializers.Serializer):
    """Query parameters for `search-memory`."""

    text = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "ILIKE substring match against `content` and `key`. Must contain 3 letters or digits in a row, "
            "or 2 next to a symbol such as `ai_` or `pr:`. Omit to return the most recent entries."
        ),
    )
    key = serializers.CharField(
        required=False,
        help_text=(
            "Exact key match — returns the single entry with this key, or nothing. Use this to "
            "re-read a known entry; `text` searches key *and* content, so it can push the row you "
            "asked for past the limit. An entry hidden only by its expiry comes back with `expired=true` "
            "and a blank `content`, and every entry it returns carries `last_changed_by_skill` / `last_changed_at`."
        ),
    )
    key_prefix = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Return only the entries whose key starts with this prefix, case-sensitive, with `%` and `_` "
            "matched literally. Use it to read one family of keys, such as `followup:<skill-name>:`; unlike "
            "`text`, it ignores what entry bodies say. Combines with every other filter."
        ),
    )
    skill_name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Return only the entries this writer created, matched against `created_by_skill` "
            "(a scout skill name or a `pipeline:*` identity). Omit to return entries from every writer."
        ),
    )
    date_from = serializers.DateTimeField(
        required=False,
        help_text="ISO-8601 inclusive lower bound on `updated_at`. Omit to skip the lower bound.",
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text=(
            "ISO-8601 exclusive upper bound on `updated_at`. Pass to walk back past the result "
            "cap on subsequent calls (cursor-style: set to the `updated_at` of the oldest entry "
            "from the prior page)."
        ),
    )
    include_expired = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Include entries whose `expires_at` has passed. Off by default so a time-boxed memory "
            "retires itself; turn it on to audit what the fleet remembered and when it lapsed."
        ),
    )
    keys_only = serializers.BooleanField(
        required=False,
        help_text=(
            "When true, blank each entry's `content` and return only keys + metadata. Use to scan "
            "which memories exist without pulling their (potentially large) bodies, then re-query "
            "the ones worth a full read. Takes precedence over `content_max_chars`."
        ),
    )
    content_max_chars = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "Truncate each entry's `content` to the first N characters (a preview). Omit for the "
            "full body. Ignored when `keys_only=true`."
        ),
    )
    content_offset = serializers.IntegerField(
        required=False,
        min_value=0,
        max_value=MAX_SCRATCHPAD_CONTENT_LENGTH,
        help_text=(
            "Start each entry's `content` at this character. Use it with `key` to read a long entry in parts: "
            "pass the `content_next_offset` of the previous read. Combines with `content_max_chars`. "
            "Earlier versions from `include_revisions` are not paged."
        ),
    )
    include_revisions = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "With `key`, also return the entry's earlier versions, newest first: what each `remember` that changed "
            "it replaced, and what a `forget` deleted, with who changed it and when. Versions are kept for two "
            "weeks, at most 10 per key. Works for a deleted key too. To restore one, `remember` its content."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=1000,
        help_text="Max rows to return (default 20, hard cap 1000).",
    )

    def validate_text(self, value: str) -> str:
        # The trigram indexes extract nothing from a term without an indexable word, so Postgres
        # reads and upper-cases every body the team holds to answer it.
        if value and not TRIGRAM_INDEXABLE_TEXT.search(value):
            raise serializers.ValidationError(
                "Use 3 letters or digits in a row, or 2 next to a symbol such as `ai_`, for example a whole word or identifier. "
                "To read one known entry, pass `key` instead."
            )
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("include_revisions") and not attrs.get("key"):
            raise serializers.ValidationError({"include_revisions": "Pass `key` to read one entry's revisions."})
        return attrs


@extend_schema_field(OpenApiTypes.STR)
class _BestEffortDateTimeField(serializers.DateTimeField):
    """A `DateTimeField` that never fails the request on an unparseable value.

    The agent computes `expires_at` itself, often from a clock it only guesses at, so a share of
    writes carry a malformed or nonsense datetime. The expiry is optional metadata; the content is
    the memory worth keeping. Coerce an unparseable value to `None` (durable) instead of rejecting
    the whole write — the same best-effort stance `run_id` takes on this serializer.

    The field presents as a plain string, not `format: date-time`, so this tolerance can run. A
    `date-time` format makes the generated MCP client reject an offset-less datetime or a bare date
    before the request leaves the caller, and the write is lost one layer above this code — the
    same reason `_BestEffortUUIDField` works, where the `uuid` format is stripped during codegen.
    """

    def run_validation(self, data: Any = empty) -> datetime | None:
        try:
            return super().run_validation(data)
        except serializers.ValidationError:
            return None


class _BestEffortUUIDField(serializers.UUIDField):
    """A `UUIDField` that never fails the request on an unparseable value.

    The scout reads its `run_id` out of the run prompt and retypes it into the write, so a share of
    writes carry a truncated or mistyped identifier. Lineage is optional metadata; the content is
    the memory worth keeping. Coerce an unparseable value to `None` (lineage left unstamped)
    instead of rejecting the whole write — the same best-effort stance `expires_at` takes on this
    serializer, and the stance the view already takes on a `run_id` that names no run on this
    project.
    """

    def run_validation(self, data: Any = empty) -> UUID | None:
        try:
            return super().run_validation(data)
        except serializers.ValidationError:
            return None


@extend_schema_field(OpenApiTypes.STR)
class _PreconditionDateTimeField(serializers.DateTimeField):
    """A `DateTimeField` that presents as a plain string and rejects a value it cannot parse.

    The plain string keeps the generated MCP client from refusing the value before the request is
    sent, for the reason `_BestEffortDateTimeField` gives. Unlike that field, an unparseable value
    fails the request. A precondition dropped as best-effort turns a guarded write into an
    unguarded one, which is the overwrite the caller asked to prevent.
    """


class RememberRequestSerializer(serializers.Serializer):
    """Request body for `remember`."""

    key = serializers.CharField(
        max_length=300,
        help_text=(
            "Short stable ID for what you're tracking, e.g. `noise:<fingerprint>`; max 300 chars, the note "
            "goes in `content`. Unique per team; re-using a key overwrites the entry. Never embed a date, "
            "timestamp, or run id (that mints a new row every run). For run state, use one fixed key and keep "
            "the timestamp in `content`."
        ),
    )
    content = serializers.CharField(
        max_length=MAX_SCRATCHPAD_CONTENT_LENGTH,
        help_text=(
            "Markdown to write. Future prompts read it verbatim and people read it directly, so structured "
            "Markdown (headings, bullets, inline code for ids) is easier to skim than a wall of prose."
        ),
    )
    run_id = _BestEffortUUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Run that authored this memory; persisted as `created_by_run_id` for lineage. "
            "Best-effort — a `run_id` that is unparseable, or that isn't a run on this project, is "
            "dropped rather than rejected, so the memory write is never lost. Omit it and the "
            "lineage still lands: a write from a scout sandbox is attributed to that sandbox's own "
            "run. A report-pipeline caller is attributed by its stage and does not pass one."
        ),
    )
    expires_at = _BestEffortDateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional ISO-8601 expiry for a memory that's only true for a while (a cooldown, a "
            "window you're watching). After this time the entry drops out of searches, so you "
            "don't have to come back and forget it. Omit for a durable memory — every write sets "
            "the whole entry, so omitting it on a later write clears an expiry set earlier. "
            "Best-effort — a value that can't be parsed or is already in the past is dropped "
            "(the memory stays durable), not rejected, so the memory write is never lost."
        ),
    )

    if_updated_at = _PreconditionDateTimeField(
        required=False,
        error_messages={
            "invalid": "`if_updated_at` must be the `updated_at` value that `scout-scratchpad-search` returned, sent back unchanged."
        },
        help_text=(
            "Optional precondition: the `updated_at` you read for this key from `scout-scratchpad-search`, "
            "sent back unchanged. The write happens only when the stored entry still has this `updated_at`. "
            "When the entry changed since you read it, or no entry has this key, nothing is written and the "
            "call returns 409 with the entry's current `updated_at`. Read the entry again and decide. "
            "Omit it to overwrite unconditionally. A value that can't be parsed is rejected, not dropped."
        ),
    )

    def validate_expires_at(self, value: datetime | None) -> datetime | None:
        # A past expiry would make the row invisible the moment it lands. Drop it rather than
        # rejecting the whole write — the content is the memory worth keeping, the expiry is not.
        if value is not None and value <= timezone.now():
            return None
        return value


class RememberConflictSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why nothing was written.")
    updated_at = serializers.CharField(
        allow_null=True,
        help_text="The stored entry's current ISO-8601 `updated_at`, or null when no entry has this key.",
    )


class ForgetRequestSerializer(serializers.Serializer):
    """Request body for `forget`."""

    key = serializers.CharField(max_length=300, help_text="Memory key to delete.")


class ForgetResponseSerializer(serializers.Serializer):
    deleted = serializers.BooleanField(help_text="Whether a row was actually removed (false if the key didn't exist).")


# --- Scout notes -----------------------------------------------------------

# Rendered into the create help_text so the documented audiences follow the allowlist itself.
_PIPELINE_AUDIENCE_LIST = ", ".join(f"`{audience}`" for audience in sorted(PIPELINE_AUDIENCES))


class ScoutNoteSerializer(serializers.Serializer):
    """`SignalScoutNote` projection used by `notes-list` and `notes-create`."""

    id = serializers.CharField(help_text="Note UUID. Pass to `scout-notes-delete` to retire the note.")
    skill_name = serializers.CharField(
        allow_blank=True,
        help_text=(
            "Who the note is addressed to: a configured scout's skill name, a pipeline audience "
            "(`pipeline:*`, e.g. `pipeline:report-research`), or blank for a general note every scout sees."
        ),
    )
    content = serializers.CharField(help_text="The note's prose, read verbatim by the run that picks it up.")
    created_at = serializers.CharField(allow_null=True, help_text="ISO-8601 creation timestamp.")
    expires_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 expiry, or null for a note that stays active until deleted.",
    )
    # Deliberately no author email here: the list rides the public `signal_scout:read` scope,
    # and member emails are gated behind the internal-scope roster (`scout-members-list`).
    created_by_name = serializers.CharField(
        allow_null=True,
        help_text="Display name of the user who left the note, or null when unavailable.",
    )
    # A plain CharField rather than a ChoiceField: `origin` is a collision-prone enum field name
    # (a saved query carries one too), and the generated enum component isn't worth an
    # ENUM_NAME_OVERRIDES entry for a small read-only projection with no frontend consumer. That
    # makes this help text the only place the value set is documented — keep it in step with
    # `SignalScoutNote.Origin`.
    origin = serializers.CharField(
        help_text=(
            "Where the note came from. `human`: left directly through this API. `report_note`: left "
            "through this API with `report_id` set, about the report its content names. "
            "`report_dismissal`: the note someone typed when they dismissed, snoozed, or restored one "
            "or more inbox reports. `report_discussion`: the question someone asked when they opened a "
            "discussion on a report. `report_feedback`: the note someone left when they rated a report "
            "useful or not. `report_reviewer_correction`: someone added or removed a suggested reviewer "
            "on a report, or a person or their agent claimed a report. The `scout-notes-list` tool "
            "description says how a scout reads each origin."
        ),
    )


class ScoutNotesQuerySerializer(serializers.Serializer):
    """Query parameters for `notes-list`."""

    skill_name = serializers.CharField(
        required=False,
        help_text=(
            "Return the notes addressed to this target plus the general (blank-target) notes for "
            "the whole fleet. Pass a configured scout's skill name or a pipeline audience "
            "(`pipeline:report-research`). Omit to browse every note on the project."
        ),
    )
    include_general = serializers.BooleanField(
        required=False,
        default=True,
        help_text=(
            "Only meaningful with `skill_name`: when false, exclude the general fleet-wide notes "
            "and return the target's own notes only."
        ),
    )
    include_expired = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Include notes whose `expires_at` has passed. Off by default so time-boxed steering retires itself.",
    )
    only_without_expiry = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Return only the standing notes, which have no `expires_at`. Pair it with `date_from` to "
            "re-read the standing notes of a recent window that the newest-first cap would hide."
        ),
    )
    date_from = serializers.DateTimeField(
        required=False,
        help_text="ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound.",
    )
    date_to = serializers.DateTimeField(
        required=False,
        help_text=(
            "ISO-8601 exclusive upper bound on `created_at`. Pass the `created_at` of the oldest "
            "note from the prior page to walk back past the result cap."
        ),
    )
    content_max_chars = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "Truncate each note's `content` to the first N characters (a preview). Omit for the "
            "full body — use this on wide scans so stacked notes can't dominate your context."
        ),
    )
    text = serializers.CharField(
        required=False,
        max_length=200,
        help_text=(
            "Return only the notes whose content contains this text, case-insensitively. Pass an "
            "entity (an error id, a flag key, a page path, an event name) to find the notes about "
            "it, including older ones the newest-first cap would hide."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_NOTES_LIST_LIMIT,
        help_text="Max rows to return (default 20, hard cap 500).",
    )


class ScoutNoteCreateRequestSerializer(serializers.Serializer):
    """Request body for `notes-create`."""

    content = serializers.CharField(
        max_length=MAX_NOTE_CONTENT_LENGTH,
        help_text=(
            "The note's prose — feedback, a pointer, or a nudge for the scout(s) to weigh on their "
            "next runs (e.g. 'we shipped a new checkout on Tuesday, watch conversion closely', "
            "'stop flagging the staging traffic spike'). Write it in Markdown; the run reads it verbatim."
        ),
    )
    skill_name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=200,
        help_text=(
            "Address the note to one scout by its skill name (exact match against a configured "
            "scout on the project — check `scout-config-list` for the roster), or to "
            "one stage of the report pipeline by its reserved audience "
            f"({_PIPELINE_AUDIENCE_LIST}); any other `pipeline:*` value is rejected. Use a pipeline "
            "audience for guidance about how reports get researched, judged, and routed rather than "
            "about what the scouts watch, so it reaches that stage and no scout. Omit or leave blank "
            "for a general note every scout sees."
        ),
    )
    report_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional id of the inbox report this note is about. The note then names the report so a "
            "scout can fetch it, and the report's activity log records that the note was left. "
            "Requires edit access to inbox reports, and the report must belong to this project. "
            "The report reference shares the note's character budget, so `content` is capped at "
            f"{MAX_REPORT_NOTE_TEXT_LENGTH} characters when this is set."
        ),
    )
    expires_at = _BestEffortDateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional ISO-8601 expiry. After this time the note drops out of the default list view, "
            "so time-boxed steering ('watch closely this week') retires itself. Omit for a note that "
            "stays active until deleted. Best-effort — a value that can't be parsed or is already in "
            "the past is dropped (the note stays active), not rejected, so the note is never lost."
        ),
    )

    def validate_expires_at(self, value: datetime | None) -> datetime | None:
        # A past expiry would hide the note the moment it lands. Drop it rather than rejecting the
        # whole call — the steering prose is what the author came to write, the expiry is not.
        if value is not None and value <= timezone.now():
            return None
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("report_id") and len(attrs.get("content", "")) > MAX_REPORT_NOTE_TEXT_LENGTH:
            raise serializers.ValidationError(
                {
                    "content": (
                        "A note about a report also stores a reference to it, so content is limited "
                        f"to {MAX_REPORT_NOTE_TEXT_LENGTH} characters when report_id is set."
                    )
                }
            )
        return attrs


# --- Emit -----------------------------------------------------------------

# Bounds the emitted finding prose so it can't approach the Temporal activity payload ceiling.
MAX_FINDING_DESCRIPTION_LENGTH = 50_000


class EvidenceEntrySerializer(serializers.Serializer):
    """One citation attached to a finding. Mirrors `SignalsScoutEvidenceEntry`."""

    source_product = serializers.CharField(
        help_text="Source the citation came from (`error_tracking`, `session_replay`, `logs`, ...).",
    )
    summary = serializers.CharField(help_text="One-sentence prose about why this evidence supports the finding.")
    entity_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Optional ID of the cited entity (issue id, recording id, log query id).",
    )


class TimeRangeSerializer(serializers.Serializer):
    date_from = serializers.CharField(help_text="ISO-8601 inclusive lower bound for the finding's window.")
    date_to = serializers.CharField(help_text="ISO-8601 inclusive upper bound for the finding's window.")


class EmitFindingRequestSerializer(serializers.Serializer):
    """Request body for `emit-finding`. Run attribution is taken from the URL path."""

    description = serializers.CharField(
        max_length=MAX_FINDING_DESCRIPTION_LENGTH,
        help_text="Canonical evidence-bundle prose. Becomes the signal's `description`.",
    )
    evidence = serializers.ListField(
        child=EvidenceEntrySerializer(),
        max_length=20,
        help_text="Citations supporting the finding. Capped at 20 entries.",
    )
    hypothesis = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional one-line hypothesis the finding tests.",
    )
    severity = serializers.ChoiceField(
        choices=[(p.value, p.value) for p in Priority],
        required=False,
        allow_null=True,
        help_text="Optional severity tag — one of P0, P1, P2, P3, P4. Informational only.",
    )
    dedupe_keys = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Optional keys for downstream dedupe (e.g. `error_tracking_issue:<id>`).",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TAG_LENGTH),
        required=False,
        max_length=MAX_TAGS_PER_FINDING,
        help_text=(
            "Optional category tags as lowercase kebab-case slugs (e.g. `cost-spike`, `silent-failure`), "
            f"max {MAX_TAGS_PER_FINDING}. Reuse the vocabulary in your `tags:<domain>:taxonomy` scratchpad entry "
            "when a tag fits; coin a new slug when a genuinely new category emerges. Near-miss formats are "
            "normalized to slugs; persisted in the signal's `extra.tags` and on the emission row."
        ),
    )
    time_range = TimeRangeSerializer(
        required=False,
        allow_null=True,
        help_text="Optional time window the finding refers to.",
    )
    mcp_trace_id = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional MCP trace id for cross-system debugging.",
    )
    finding_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_FINDING_ID_LENGTH,
        help_text="Stable id for this finding, baked into the signal's source_id for traceability. NOT a dedupe key — re-emitting the same id creates another signal.",
    )


class EmitFindingResponseSerializer(serializers.Serializer):
    finding_id = serializers.CharField(help_text="Stable id for the finding (echoed back from request, or generated).")
    emitted = serializers.BooleanField(help_text="Whether `emit_signal` was actually fired.")
    skipped_reason = serializers.CharField(
        allow_null=True,
        help_text="`ai_processing_not_approved` | `source_disabled` | null when emitted normally.",
    )
    remediation = serializers.CharField(
        allow_null=True,
        help_text=(
            "One-line, actionable next step when `skipped_reason` is set and the block is fixable "
            "(e.g. an org admin must approve AI data processing). Null when emitted normally or the "
            "skip isn't something the scout can act on."
        ),
    )


# --- Report authoring (emit_report / edit_report) --------------------------


class ReportEvidenceSerializer(serializers.Serializer):
    """One observation backing an authored report — becomes a bound signal row on the report."""

    description = serializers.CharField(
        max_length=MAX_EVIDENCE_DESCRIPTION_LENGTH,
        help_text="Prose for this observation. Embedded and rendered to the safety/research surfaces.",
    )
    source_id = serializers.CharField(
        help_text="Stable id for this observation within the report (lets a later edit address it).",
    )


class SuggestedReviewerSerializer(serializers.Serializer):
    """One suggested reviewer — identified by `github_login`, `user_uuid`, or both.

    A reviewer is a PostHog user, so a `user_uuid` only has to name an org member of this team: a
    member with no linked GitHub account routes the report like anyone else. A `user_uuid` that
    isn't an org member of this team is rejected — so a reviewer is never silently dropped."""

    github_login = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=200,
        help_text=(
            "GitHub login (case-insensitive, stored lowercased) — e.g. `octocat`, no `@`, no display "
            "name. Resolve one via `scout-members-list` (each member row carries a resolved "
            "`github_login`) or git history when you only have a name."
        ),
    )
    user_uuid = serializers.UUIDField(
        required=False,
        help_text=(
            "PostHog user UUID (e.g. from `scout-members-list`, or an entity's `created_by`). Use "
            "this when you know the PostHog user, whether or not they have a GitHub handle — every "
            "member is routable this way. Must be a concrete UUID; the `@me` alias is not valid here."
        ),
    )

    reason = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=500,
        help_text=(
            "One sentence of evidence for WHY this person: what ties them to the affected surface "
            "(e.g. 'authored 4 of the last 10 commits touching products/tracing/mcp/', 'human "
            "correction routed the prior tracing report to them'). Persisted on the report so the "
            "routing is auditable — always set it when you can name the evidence; 'precedent' alone "
            "is weak, prefer code-derived ownership."
        ),
    )

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("github_login") and not attrs.get("user_uuid"):
            raise serializers.ValidationError("Each reviewer must include `github_login` or `user_uuid` (or both).")
        return attrs


class ReportLinkWriteSerializer(serializers.Serializer):
    """One typed, directed link to write on the report being emitted or edited."""

    kind = serializers.ChoiceField(
        choices=ReportLinkKind.choices,
        help_text=(
            "How this report relates to `report_id`. `depends_on` for work that cannot land "
            "until the other report's fix does, `part_of` for one piece of a larger report, "
            "`follow_up_of` for work the other report left behind, `duplicate_of` for the same "
            "problem filed twice, and `recurrence_of` for a problem a resolved report already covered."
        ),
    )
    report_id = serializers.CharField(help_text="Id of the report to link to. Must be another report in this project.")
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_REPORT_LINK_REASON_LENGTH,
        help_text="Optional one-line note on why the reports are linked this way.",
    )


_REPORT_METRICS_WRITE_HELP = (
    "Mark one metric `primary` for the key observation and the rest `supporting`, for users, "
    "sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an "
    "InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode "
    f"sources, with at most {MAX_LIVE_METRIC_QUERY_POINTS} estimated longitudinal points. An "
    "affected-users metric counts distinct people through one series with `math: dau`; never sum "
    "its buckets. A `value`/`value_at` snapshot is only an optional cached fallback, and a metric "
    "without a query is invalid."
)

_SUGGESTED_PROMPTS_BOUNDS_HELP = (
    f"The report stores at most {MAX_SUGGESTED_PROMPTS} unique prompts of up to {MAX_SUGGESTED_PROMPT_LENGTH} "
    "characters each. A prompt past those bounds is left out, not cut, and the rest of the report is "
    "stored. `quality_hints` says which bound left a prompt out."
)


class SourceIssueWriteSerializer(serializers.Serializer):
    """One external issue the report is about."""

    url = serializers.CharField(
        max_length=500,
        help_text=(
            "The issue's URL, `https://github.com/<owner>/<repo>/issues/<number>`. Only GitHub issues are "
            "accepted today. Pull request URLs are rejected."
        ),
    )

    def validate_url(self, value: str) -> str:
        if parse_source_issue_url(value) is None:
            raise serializers.ValidationError(
                "Not a GitHub issue URL. Use https://github.com/<owner>/<repo>/issues/<number>."
            )
        return value


_SOURCE_ISSUES_HELP = (
    "The GitHub issues this report is about, when the finding came from an issue tracker. Pass the "
    "issue whenever the report is about one, so the report links back to it: a GitHub issue signal "
    "for the same issue then joins this report instead of opening a second one. When the project "
    "turned on GitHub issue comments, the issue gets one comment that links the report once its "
    "GitHub source ingests the issue. At most "
    f"{MAX_SOURCE_ISSUES_PER_WRITE} per call."
)


class EmitReportRequestSerializer(serializers.Serializer):
    """Request body for the scout `emit-report` action and the inbox report `create` action. A scout run is
    taken from the URL path; a person is the authenticated caller."""

    title = serializers.CharField(
        max_length=MAX_REPORT_TITLE_LENGTH,
        help_text=(
            "One-line report title the inbox shows. Conventional-commit style "
            "(`type(scope): description`, e.g. `fix(insights): missing series color`) renders with "
            "type/scope styling."
        ),
    )
    summary = serializers.CharField(
        help_text=(
            "The report body the inbox shows. Markdown is supported (headings, lists, code, links; "
            "images are not rendered). Lead with one plain declarative sentence — the inbox card uses "
            "your first line verbatim as the headline (~140 chars, emphasis stripped), then renders the "
            "full markdown in the detail view. A heading, or a bold label on a line of its own with a "
            "blank line above it, marks a section that a threaded Slack delivery splits into its own reply."
        ),
    )
    evidence = serializers.ListField(
        child=ReportEvidenceSerializer(),
        min_length=1,
        help_text="The observations backing the report — each becomes a bound signal. At least one.",
    )
    actionability_explanation = serializers.CharField(
        help_text="2-3 sentence evidence-grounded justification for the actionability call below.",
    )
    actionability = serializers.ChoiceField(
        choices=[(c.value, c.value) for c in ActionabilityChoice],
        help_text=(
            "The scout's actionability call: `immediately_actionable` -> the report surfaces READY; "
            "`requires_human_input` -> PENDING_INPUT; `not_actionable` -> suppressed. A safety-judge "
            "failure suppresses the report regardless. A root cause you have not found is not human "
            "input: a report that names the evidence, the code surface, or a reproducible failure "
            "path is `immediately_actionable`, because investigating it is the action. Reserve "
            "`requires_human_input` for a report blocked on a decision only a person can make."
        ),
    )
    already_addressed = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Whether the issue is already being handled — fixed in recent changes, or with a fix in "
            "flight (an open PR, a recently active branch, an assigned / in-progress issue or agent "
            "task). Gates autostart of a scout report, so a wrong `false` opens a duplicate PR. Tracked separately."
        ),
    )
    repository = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional repo for opening a draft PR, by autostart of a scout report or by a person from the inbox. Pass "
            "`owner/repo` whenever you can say where a fix would land. Nothing selects a repository for you: "
            "omit the field when you can't tell, and the report records no repository unless its text links "
            "exactly one connected repo, so it cannot autostart a draft PR. Keep the `NO_REPO` sentinel for "
            "the rare report where nothing under version control could change, since a skill body, a config "
            "file, or a doc still lives in a repo."
        ),
    )
    priority = serializers.ChoiceField(
        required=False,
        allow_null=True,
        choices=[(p.value, p.value) for p in Priority],
        help_text="Optional priority (`P0`-`P4`). Required for autostart; pair with `priority_explanation`.",
    )
    priority_explanation = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="2-3 sentence justification for `priority`. Required when `priority` is set.",
    )
    suggested_reviewers = serializers.ListField(
        required=False,
        child=SuggestedReviewerSerializer(),
        max_length=MAX_SUGGESTED_REVIEWERS,
        help_text=(
            "Optional reviewers to route the report to (each a `github_login` and/or `user_uuid`). This is "
            "the primary way a report reaches a human — the inbox floats a reviewer's own reports to the top "
            "of their inbox even when no PR is involved — so set it whenever you can name a plausible owner. "
            "On a scout report it also gates autostart: a PR opens only if at least one reviewer clears their "
            "autonomy threshold. A report a person files never autostarts."
        ),
    )
    charts = serializers.ListField(
        required=False,
        child=ReportChartSerializer(),
        max_length=MAX_REPORT_CHARTS,
        help_text=(
            "Optional charts to attach to the report — the inbox renders them inline, so a metric move "
            "is something the reader sees rather than a number they take on trust. Attach one whenever "
            "the finding rests on a trend, a spike, or a comparison you already queried. Reference a "
            "chart from `summary` as `[label](chart:<chart_id>)` to place it in the body; an "
            "unreferenced chart renders below the summary."
        ),
    )
    metrics = serializers.ListField(
        required=False,
        child=ReportMetricWriteSerializer(),
        max_length=MAX_REPORT_METRICS,
        help_text=(f"Optional typed impact measurements, at most {MAX_REPORT_METRICS}. " + _REPORT_METRICS_WRITE_HELP),
    )
    suggested_prompts = serializers.ListField(
        required=False,
        child=serializers.CharField(max_length=MAX_SUGGESTED_PROMPT_REQUEST_LENGTH),
        max_length=MAX_SUGGESTED_PROMPTS_PER_REQUEST,
        help_text=(
            "Optional follow-up prompts to offer above the report's `Ask AI` box: questions to ask, or "
            "next-step actions to request (e.g. carrying out the report's recommendation). The reader "
            "clicks one to fill the box with it, then sends or edits it. Write the prompts your own "
            "research left open, phrased as the reader would send them. " + _SUGGESTED_PROMPTS_BOUNDS_HELP
        ),
    )
    links = serializers.ListField(
        required=False,
        child=ReportLinkWriteSerializer(),
        max_length=MAX_REPORT_LINKS_PER_WRITE,
        help_text=(
            "Typed, directed links from the new report to reports that already exist. Send them here, "
            "not in a later `edit-report` call, because autostart reads them when the report is created: "
            "a `duplicate_of` link to a report that already has a pull request, or a `depends_on` link to "
            "a report with no pull request yet, stops a second draft PR. Only the new report gets a row, "
            "so link from the side the sentence starts at. Links of the same kind must stay acyclic and "
            "every report must be in this project."
        ),
    )
    source_issues = serializers.ListField(
        required=False,
        child=SourceIssueWriteSerializer(),
        max_length=MAX_SOURCE_ISSUES_PER_WRITE,
        help_text=_SOURCE_ISSUES_HELP,
    )
    tags = serializers.ListField(
        required=False,
        child=serializers.CharField(),
        max_length=SignalReport.MAX_TAGS,
        help_text=(
            f"Optional slug tags that group the report with related ones, at most {SignalReport.MAX_TAGS}. "
            "Write lowercase kebab-case slugs that name the category of the report (`cost-spike`, "
            "`tracking-gap`), not the specific entity. Reuse a slug the project already uses before you "
            "coin a new one. Near-miss formats are normalized to slugs, and a tag that is empty or "
            f"longer than {SignalReport.MAX_TAG_LENGTH} characters after normalization is rejected."
        ),
    )
    idempotency_key = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_IDEMPOTENCY_KEY_LENGTH,
        help_text=(
            "Optional name for this emission, unique within a scout's run or within a person's own reports. "
            "Reuse it verbatim to retry a call "
            "whose outcome you don't know (a timeout, a dropped connection): the retry returns the "
            "report the first call authored, with `idempotent_replay` true, instead of a second report. "
            "Omit it and the report's own content is the key, which covers a retry of the identical "
            "call — pass one when a retry might reword the report."
        ),
    )

    def validate(self, attrs: dict) -> dict:
        if attrs.get("priority") and not attrs.get("priority_explanation"):
            raise serializers.ValidationError(
                {
                    "priority_explanation": (
                        "Required when `priority` is set. Add a 2-3 sentence justification for the priority, "
                        "or omit `priority`."
                    )
                }
            )
        return attrs


_BRIEF_HELP = (
    "One or two plain sentences that say what you found and, when the report needs a person, what you need "
    "from them. A reader should know from the brief alone whether to open the report. A Slack post of the "
    "report leads with it. Plain text on one line: markdown and links are not rendered, and line breaks "
    "are joined into one line. Leave out your own name, the run date, and openers such as `Summary for`. "
    f"The report stores at most {MAX_REPORT_BRIEF_LENGTH} characters. A longer brief is left out, not cut, "
    "the rest of the report is stored, and `quality_hints` says so."
)


class ScoutEmitReportRequestSerializer(EmitReportRequestSerializer):
    """Request body for the scout `emit-report` action. Only scouts write a brief for now, so the inbox
    report `create` action takes the base body without it."""

    brief = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=MAX_REPORT_BRIEF_REQUEST_LENGTH,
        help_text="Optional. " + _BRIEF_HELP,
    )


class ReportQualityHintSerializer(serializers.Serializer):
    check_id = serializers.CharField(help_text="Stable id of the quality check, e.g. `literal_newline_escapes`.")
    severity = serializers.ChoiceField(
        choices=ReportQualityHintSeverity.choices,
        help_text="`repair`: the text was fixed before it was stored. `hint`: the text was stored as sent.",
    )
    field = serializers.ChoiceField(choices=ReportQualityHintField.choices, help_text="The field the check matched.")
    message = serializers.CharField(help_text="What the check found and what to do next time.")


QUALITY_HINTS_HELP_TEXT = (
    "Quality checks the title, summary, brief, or suggested prompts matched. A `repair` hint means what was "
    "stored differs from what you sent: escape the JSON one time only next time, and keep the brief and "
    "suggested prompts within their bounds. A `hint` means the text was stored as sent: "
    "correct it with edit_report if the hint applies. Empty when no check matched."
)


class EmitReportResponseSerializer(serializers.Serializer):
    report_id = serializers.CharField(
        allow_null=True,
        help_text=(
            "The authored report's id (null only when a preflight gate skipped the call). Returned even when "
            "suppressed, so you can edit/dedup against it. With `source_issue_already_reported`, the id of the "
            "open report that already names the issue: edit that report."
        ),
    )
    report_status = serializers.CharField(
        allow_null=True,
        help_text=(
            "Birth status: `ready` | `pending_input` | `suppressed`, or null when gate-skipped. With "
            "`source_issue_already_reported`, the current status of the open report."
        ),
    )
    emitted = serializers.BooleanField(
        help_text="True when the report actually surfaced in the inbox (READY or PENDING_INPUT).",
    )
    skipped_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "`scout_config_missing` | `scout_emit_disabled` | `ai_processing_not_approved` | `source_disabled` "
            "| `source_issue_already_reported` | null when a report was authored. "
            "`source_issue_already_reported` means an open report already names one of your `source_issues`, so "
            "no report was created: add your findings to the report in `report_id` with edit-report."
        ),
    )
    safety_explanation = serializers.CharField(
        allow_null=True,
        help_text="When the safety judge suppressed the report, why; null when safe.",
    )
    remediation = serializers.CharField(
        allow_null=True,
        help_text=(
            "One-line, actionable next step when `skipped_reason` is set and the block is fixable "
            "(e.g. an org admin must approve AI data processing). Null when the report was authored "
            "or the skip isn't something the scout can act on."
        ),
    )
    idempotent_replay = serializers.BooleanField(
        help_text=(
            "True when this call authored nothing because the emission had already landed — the fields "
            "above describe that first report. Expected on a retry; treat the report as filed and don't "
            "send it again."
        ),
    )
    quality_hints = serializers.ListField(child=ReportQualityHintSerializer(), help_text=QUALITY_HINTS_HELP_TEXT)


class EditReportRequestSerializer(ReviewerProposalSerializer):
    """Request body for `edit-report`. Can target ANY of the team's inbox reports, not just scout-authored ones."""

    reviewer_outcome_reason = serializers.CharField(
        required=False,
        max_length=500,
        help_text=(
            "Why no suitable owner exists, with `reviewer_outcome: no_suitable_owner`. Required to clear a "
            "report that already has suggested reviewers: without it the current reviewers stay and the "
            "response carries a warning. The reason is recorded in the report's work log."
        ),
    )
    report_id = serializers.CharField(help_text="Id of the report to edit (must belong to this project).")
    title = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_REPORT_TITLE_LENGTH,
        help_text=(
            "Optional new title. Conventional-commit style (`type(scope): description`) renders with "
            "type/scope styling. The pipeline may later re-research and overwrite it."
        ),
    )
    summary = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_REPORT_SUMMARY_LENGTH,
        help_text=(
            "Optional new summary. Markdown is supported (headings, lists, code, links; images are not "
            "rendered); lead with one plain declarative sentence — it becomes the inbox card headline. "
            "A heading, or a bold label on a line of its own with a blank line above it, marks a section "
            "that a threaded Slack delivery splits into its own reply. The pipeline may later re-research "
            "and overwrite it."
        ),
    )
    brief = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=MAX_REPORT_BRIEF_REQUEST_LENGTH,
        help_text=(
            "Optional new brief. Omit it (or send null) to keep the stored brief, and send an empty string to "
            "clear it. When you rewrite the summary of a report that has a brief, check that the brief still "
            "matches and send a new one if it does not. " + _BRIEF_HELP
        ),
    )
    append_note = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_NOTE_CONTENT_LENGTH,
        help_text=(
            "Optional free-form note to append to the report's work log, attributed to this scout. "
            "Prefer it over rewriting a report you did not author: a note is additive and keeps the audit trail."
        ),
    )
    corroboration_only = serializers.BooleanField(
        required=False,
        help_text=(
            "Set only when `append_note` confirms the finding with no new information. The first four "
            "confirmations stay in the work log as entries; later ones only raise the report's "
            "corroboration count. Other notes always stay in the work log."
        ),
    )
    append_evidence = serializers.ListField(
        required=False,
        allow_null=True,
        child=ReportEvidenceSerializer(),
        max_length=MAX_REPORT_SIGNALS,
        help_text=(
            "Optional observations to add to the report's evidence rail, each becoming a bound signal "
            "attributed to this scout — adds to the report's evidence rather than replacing it. Use "
            "this for a new observation a reader should be able to check, and `append_note` for "
            "commentary (the owning team knows, a deploy fixed it). The report's signal count and "
            "weight move with the appended rows. Emit plus every append share a cap of "
            f"{MAX_REPORT_SIGNALS} signals per report."
        ),
    )
    suggested_reviewers = serializers.ListField(
        required=False,
        child=SuggestedReviewerSerializer(),
        max_length=MAX_SUGGESTED_REVIEWERS,
        help_text=(
            "Optional reviewers to set on the report (each a `github_login` and/or `user_uuid`), replacing "
            "any existing list. Use this to route a report that surfaced with no reviewer — it re-runs "
            "autostart, so a report that was missing a qualifying reviewer can now open a draft PR. An "
            "empty list clears automatic reviewers when correction rules are enabled. Pins, exclusions, and confirmed lists are preserved. "
            "Pass expected_reviewers from the report reviewer_assignment.state read before selection."
        ),
    )
    repository = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional repository to point the report at, as `owner/repo` — the fix for a report that "
            "surfaced against the wrong codebase, so you correct it in place instead of filing a "
            "duplicate. It replaces the report's current target and re-runs autostart, so a report "
            "that had no repository to open a PR against can now open a draft PR. Omit the field to "
            "leave the target as it is, and pass the `NO_REPO` sentinel for a report where nothing "
            "under version control could change. The response's `repository` reads the target back from "
            "the report, and the call fails when the target you named did not land."
        ),
    )
    charts = serializers.ListField(
        required=False,
        allow_null=True,
        child=ReportChartSerializer(),
        max_length=MAX_REPORT_CHARTS,
        help_text=(
            "The full set of charts the report should show. Replaces the report's charts rather than "
            "adding to them, the way `summary` replaces the summary — so read the report first and send "
            "every chart you want kept. Omit the field (or send null) to leave the report's existing "
            "charts untouched, and send an empty list to take them all down."
        ),
    )
    metrics = serializers.ListField(
        required=False,
        allow_null=True,
        child=ReportMetricWriteSerializer(),
        max_length=MAX_REPORT_METRICS,
        help_text=(
            f"The report's full impact-metric set, at most {MAX_REPORT_METRICS}. Omit it or send null to "
            "keep the current set, send an empty list to clear it, or send the complete replacement. "
            + _REPORT_METRICS_WRITE_HELP
        ),
    )
    suggested_prompts = serializers.ListField(
        required=False,
        allow_null=True,
        child=serializers.CharField(max_length=MAX_SUGGESTED_PROMPT_REQUEST_LENGTH),
        max_length=MAX_SUGGESTED_PROMPTS_PER_REQUEST,
        help_text=(
            "The full set of follow-up prompts (questions or next-step actions) the report should "
            "offer above its `Ask AI` box. Replaces the report's prompts rather than adding to them, "
            "so send every one you want kept. Omit the field (or send null) to leave them untouched, "
            "and send an empty list to take them down, which is what you want once a rewrite has "
            "left them pointing at the old report. " + _SUGGESTED_PROMPTS_BOUNDS_HELP + " When every prompt you "
            "send is left out, the stored prompts stay as they were."
        ),
    )
    links = serializers.ListField(
        required=False,
        child=ReportLinkWriteSerializer(),
        max_length=MAX_REPORT_LINKS_PER_WRITE,
        help_text=(
            "Typed, directed links from this report to others, recording how the work relates. Use "
            "`depends_on` when you split one finding into a stack and the second report's fix cannot "
            "land until the first one's does, so the order is recorded rather than left to a reader "
            "of the diffs. Additive: links join what the report already has rather than replacing "
            "them, and only this report gets a row, so link from the side the sentence starts at. "
            "Links of the same kind must stay acyclic and every report must be in this project."
        ),
    )
    source_issues = serializers.ListField(
        required=False,
        child=SourceIssueWriteSerializer(),
        max_length=MAX_SOURCE_ISSUES_PER_WRITE,
        help_text=(
            f"{_SOURCE_ISSUES_HELP} Additive: issues join the ones the report already names, and an issue "
            "it already names is skipped. Only a newly added issue gets a comment."
        ),
    )
    pull_requests = serializers.ListField(
        required=False,
        child=serializers.URLField(max_length=2048),
        max_length=MAX_PULL_REQUESTS_PER_WRITE,
        help_text=(
            "GitHub pull request URLs (`https://github.com/<owner>/<repo>/pull/<number>`) that fix what this "
            "report describes, when you found a fix that a person or another agent already opened. A linked "
            "pull request is the report's implementation: the report resolves on its own when every linked "
            "pull request is closed or merged and at least one merged, and a merged pull request resolves it at "
            "once. Additive: a pull request the report already links is skipped. Linking does not claim the "
            "report and does not change the pull request itself (no labels, reviewers, or ready-for-review). "
            "Link only a pull request whose diff targets this report's cause. The edit refuses a pull request "
            "outside the report's repository, one GitHub cannot read, and one closed without merging. "
            f"At most {MAX_PULL_REQUESTS_PER_WRITE} per call."
        ),
    )
    tags = serializers.ListField(
        required=False,
        allow_null=True,
        child=serializers.CharField(),
        max_length=SignalReport.MAX_TAGS,
        help_text=(
            f"The report's full set of slug tags, at most {SignalReport.MAX_TAGS}. Replaces the report's "
            "tags rather than adding to them, so send every tag you want kept. Omit the field (or send "
            "null) to leave them untouched, and send an empty list to remove them. Reuse a slug the "
            "project already uses before you coin a new one."
        ),
    )
    supersedes_implementation = serializers.BooleanField(
        required=False,
        help_text=(
            "Set this only when your rewrite changes what the fix should be: a different root cause, "
            "a different file or layer, a materially wider or narrower scope. More evidence for the "
            "same fix is not a reason, because the report's open pull request already implements it: "
            "put that in `append_note`. "
            "Setting it true records a replacement decision for a ready report. Policy and eligibility "
            "checks gate the replacement. The existing pull request closes only after a successful, "
            "verified replacement. Technical failures retry automatically; policy blocks wait for a new "
            "edit or research trigger. Only honored alongside a `title` or `summary` that actually changes, "
            "and only within the first four content revisions, including revisions that did not request replacement. "
            "When the flag is not applied, `warnings` says why."
        ),
    )
    actionability = serializers.ChoiceField(
        required=False,
        allow_null=True,
        choices=[(c.value, c.value) for c in ActionabilityChoice],
        help_text=(
            "Optional new actionability call, for when new evidence changed your judgment. Replaces the "
            "report's actionability decision and re-runs autostart: `immediately_actionable` can open a "
            "draft PR, `requires_human_input` and `not_actionable` stop autostart from opening one. The "
            "report's inbox status does not change. Send it with `actionability_explanation`, and with "
            "`already_addressed` when the issue is handled, since the three replace the decision as one unit."
        ),
    )
    actionability_explanation = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="2-3 sentence evidence-grounded justification for `actionability`. Required when you set it.",
    )
    already_addressed = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=(
            "Whether the issue is already handled: fixed, or with a fix in flight. Part of the actionability "
            "decision, so it requires `actionability` and `actionability_explanation` too; omitted means false. "
            "Set it when a fix lands or starts, so autostart does not open a duplicate PR."
        ),
    )
    priority = serializers.ChoiceField(
        required=False,
        allow_null=True,
        choices=[(p.value, p.value) for p in Priority],
        help_text=(
            "Optional new priority (`P0`-`P4`), for when the issue escalated or eased. Replaces the report's "
            "priority and re-runs autostart, which needs a priority to open a draft PR. Requires "
            "`priority_explanation`."
        ),
    )
    priority_explanation = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="2-3 sentence justification for `priority`. Required when `priority` is set.",
    )

    def validate(self, attrs: dict) -> dict:
        """Reject a body field this serializer does not declare.

        The tool definition the scout reads and this endpoint deploy separately, so a scout can send a
        field a running backend does not know yet. DRF drops an undeclared key without a word, which
        turns a correction the caller asked for into a call that reports success and changes nothing.
        Failing the whole edit says so, and costs the caller a retry rather than a wrong report.
        """
        unknown = sorted(set(self.initial_data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError(f"unknown fields: {', '.join(unknown)}")
        return attrs


class EditReportWarningSerializer(serializers.Serializer):
    field = serializers.CharField(help_text="The request field the edit did not apply.")
    message = serializers.CharField(help_text="Why the field was not applied. The rest of the edit landed.")


class EditReportResponseSerializer(serializers.Serializer):
    report_id = serializers.CharField(help_text="Id of the edited report.")
    updated_fields = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Which presentation fields changed (`title`, `summary`, `brief`); empty if only a note was appended."
        ),
    )
    note_appended = serializers.BooleanField(
        help_text=(
            "Whether the edit included a note. True for a collapsed corroboration too, where the "
            "report's count moves and no work-log entry is written. Read `corroboration_collapsed` "
            "to tell the two apart."
        ),
    )
    evidence_appended = serializers.IntegerField(
        help_text="How many observations this edit added to the report's evidence rail; 0 if none."
    )
    links_appended = serializers.IntegerField(
        help_text="How many typed report-to-report links this edit wrote; 0 if none."
    )
    source_issues_appended = serializers.IntegerField(
        help_text="How many source issues this edit added that the report did not name yet; 0 if none."
    )
    pull_requests_linked = serializers.IntegerField(
        help_text="How many pull requests this edit linked that the report did not link yet; 0 if none."
    )
    reviewers_set = serializers.BooleanField(help_text="Whether the report's suggested reviewers were replaced.")
    repository_set = serializers.BooleanField(
        help_text="Whether the report's repository was replaced (true for a cleared target too)."
    )
    repository = serializers.CharField(
        allow_null=True,
        help_text=(
            "The repository the report points at now, read back from the report rather than echoed "
            "from the request; null when the report has no target. Compare it with the `repository` "
            "you sent to confirm the correction landed."
        ),
    )
    charts_set = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "How many charts the report now shows, or null if the edit left its charts as they were "
            "(the field omitted, or a re-send of what was already stored). 0 means the edit took the "
            "report's charts down."
        ),
    )
    metrics_set = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "How many impact metrics the report now shows, or null when untouched/unchanged. "
            "0 means the edit removed every metric."
        ),
    )
    suggested_prompts_set = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "How many prompts the report now suggests, or null if the edit left them as they were "
            "(the field omitted, or a re-send of what was already stored). 0 means the edit took the "
            "report's suggested prompts down."
        ),
    )
    tags_set = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "How many tags the report now carries, or null if the edit left them as they were "
            "(the field omitted, or a re-send of what was already stored). 0 means the edit removed "
            "the report's tags."
        ),
    )
    is_content_revision = serializers.BooleanField(
        help_text=(
            "Whether this edit actually rewrote the report's title or summary. False for a note, a "
            "reviewer change, or a re-send of the text the report already had."
        ),
    )
    content_revision_count = serializers.IntegerField(
        help_text="How many times a scout has rewritten this report's title or summary, counting this edit.",
    )
    supersedes_implementation = serializers.BooleanField(
        help_text=(
            "Whether the edit recorded that the report's pull request should be replaced. False when "
            "you did not ask for it, when the edit changed no content, or when the report has already been rewritten too many times."
        ),
    )
    decision_fields_set = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Which work decisions the edit replaced (`actionability`, `priority`). Empty when you set "
            "none, or re-sent the decisions the report already held."
        ),
    )
    warnings = serializers.ListField(
        child=EditReportWarningSerializer(),
        help_text="Request fields the edit did not apply, each with the reason. Empty when every field applied.",
    )
    quality_hints = serializers.ListField(child=ReportQualityHintSerializer(), help_text=QUALITY_HINTS_HELP_TEXT)
    corroboration_collapsed = serializers.BooleanField(
        help_text=(
            "Whether your note raised the report's corroboration count instead of landing as its own "
            "entry. Only notes marked corroboration_only can collapse; free-form notes remain in the work log."
        ),
    )


# --- Project profile ------------------------------------------------------


class ProductIntentEntrySerializer(serializers.Serializer):
    """One row in `inventory.product_intents`."""

    product_type = serializers.CharField(help_text="Product key the team signaled intent to use.")
    activated_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the team activated the product, or null if intent only.",
    )
    created_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the intent was first recorded.",
    )


class IntegrationEntrySerializer(serializers.Serializer):
    """One row in `inventory.integrations`. Sensitive config is intentionally excluded."""

    kind = serializers.CharField(help_text="Integration kind (e.g. `slack`, `github`, `linear`).")
    created_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the integration was connected.",
    )


class ExternalDataSourceEntrySerializer(serializers.Serializer):
    """One row in `inventory.external_data_sources`."""

    source_type = serializers.CharField(help_text="Warehouse source type (e.g. `Stripe`, `Postgres`, `BigQuery`).")
    status = serializers.CharField(help_text="Current sync status (`Running`, `Failed`, `Paused`, etc.).")
    prefix = serializers.CharField(allow_blank=True, help_text="Schema prefix used by this source, if any.")
    created_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the source was connected.",
    )
    last_run_at = serializers.CharField(
        allow_null=True,
        help_text=(
            "ISO-8601 timestamp of the most recent completed sync job, or null if this source has "
            "never completed a sync. Use this to tell a healthy source apart from one stuck in "
            "`Running` that has imported zero rows — `status` alone conflates the two."
        ),
    )
    latest_error = serializers.CharField(
        allow_null=True,
        help_text="Newest schema-level sync error for this source, or null if no schema is erroring.",
    )


class SignalSourceConfigEntrySerializer(serializers.Serializer):
    """One row in either bucket of `inventory.signal_source_configs`."""

    source_product = serializers.CharField(help_text="Source product the config applies to.")
    source_type = serializers.CharField(help_text="Source type within the product.")


class SignalSourceConfigsBucketsSerializer(serializers.Serializer):
    """`inventory.signal_source_configs` split into enabled and disabled buckets."""

    enabled = serializers.ListField(
        child=SignalSourceConfigEntrySerializer(),
        help_text="Source configs the team has explicitly enabled.",
    )
    disabled = serializers.ListField(
        child=SignalSourceConfigEntrySerializer(),
        help_text="Source configs the team has explicitly disabled (different from never wired up).",
    )


class EmitEligibilitySerializer(serializers.Serializer):
    """`inventory.emit_eligibility` — whether the calling scout's findings and reports can reach the inbox."""

    ai_processing_approved = serializers.BooleanField(
        help_text="Whether the organization has approved AI data processing (an org-level gate on all scout emits).",
    )
    source_enabled = serializers.BooleanField(
        help_text="Whether the `signals_scout` signal source is enabled for this team.",
    )
    scout_emit_enabled = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether the calling scout's own config can write, as opposed to running in dry-run "
            "(`emit=false`), where it investigates but everything it writes is discarded. Null when the "
            "read is not from a scout run, so no single scout's config applies."
        ),
    )
    can_emit = serializers.BooleanField(
        help_text=(
            "True only when every gate passes, so this scout's findings and reports (both channels) "
            "actually reach the inbox. When False, every write is dropped or refused — quick-close "
            "instead of doing throwaway investigation. Read this one value: it accounts for the "
            "calling scout's own dry-run posture as well as the team-wide gates, and it is the same "
            "gate `emit-report` and `edit-report` apply at write time."
        ),
    )
    blocking_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "Which gate blocks the write: `scout_emit_disabled`, `scout_config_missing`, "
            "`ai_processing_not_approved`, or `source_disabled`. Null when `can_emit` is True. Matches "
            "the `skipped_reason` `emit-report` returns for the same block."
        ),
    )
    remediation = serializers.CharField(
        allow_null=True,
        help_text="One-line next step to unblock writes when `can_emit` is False; null when writes can flow.",
    )


class ScoutFleetEntrySerializer(serializers.Serializer):
    """One scout in either bucket of `inventory.scout_fleet`."""

    skill_name = serializers.CharField(help_text="The skill this config schedules as a scout.")
    run_interval_minutes = serializers.IntegerField(
        help_text="Minutes between runs when no cron schedule is set (default 1440, every 24 hours).",
    )
    run_cron_schedule = serializers.CharField(
        allow_null=True,
        help_text="Optional cron expression, evaluated in the project timezone. Takes precedence over the interval.",
    )
    emit = serializers.BooleanField(
        help_text=(
            "Whether this scout's findings actually reach the inbox. False means dry-run: it runs and "
            "logs but emits nothing, so its silence says nothing about the surface it watches."
        ),
    )
    last_run_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the coordinator last dispatched this scout, or null if it has never run.",
    )
    last_emitted_at = serializers.CharField(
        allow_null=True,
        help_text=(
            "ISO-8601 timestamp this scout last produced output on either channel (a finding, or an "
            "authored/edited report), within `emitted_lookback_days`. Null means quiet for at least "
            "that window, not never."
        ),
    )
    not_running_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why this scout is in the `disabled` bucket: `turned_off` (a person or seed posture set it "
            "off), `auto_paused` (the system paused it), or `skill_unavailable` (left on, but its skill "
            "was deleted, superseded, or withheld, so it never dispatches). Null for scouts that "
            "actually run."
        ),
    )
    pause_reason = serializers.CharField(
        allow_null=True,
        help_text=(
            "The cause behind an `auto_paused` entry: `no_output`, `ignored`, or `repeated_failures`. "
            "Null for every other entry."
        ),
    )


class ScoutFleetSerializer(serializers.Serializer):
    """`inventory.scout_fleet` — the other scouts running on this project, split by enablement."""

    enabled = serializers.ListField(
        child=ScoutFleetEntrySerializer(),
        help_text="Scouts that actually run on this team: enabled, with a live skill the coordinator dispatches.",
    )
    disabled = serializers.ListField(
        child=ScoutFleetEntrySerializer(),
        help_text=(
            "Scouts that do not run, each carrying a `not_running_reason` — turned off, or left on with a "
            "skill that can't dispatch. Different from a surface no scout ever covered."
        ),
    )
    emitted_lookback_days = serializers.IntegerField(
        help_text="The window `last_emitted_at` was resolved over, so a null reads as 'quiet', not 'never'.",
    )


class InboxReportStatusBucketSerializer(serializers.Serializer):
    """One bucket in `inventory.existing_inbox_reports.by_status`."""

    status = serializers.CharField(help_text="Report status (e.g. `potential`, `candidate`, `ready`).")
    count = serializers.IntegerField(help_text="Number of reports in this status (excludes deleted/suppressed).")


class ExistingInboxReportsSerializer(serializers.Serializer):
    """`inventory.existing_inbox_reports` — what's already been surfaced to the inbox."""

    total = serializers.IntegerField(help_text="Total non-deleted, non-suppressed reports for this team.")
    by_status = serializers.ListField(
        child=InboxReportStatusBucketSerializer(),
        help_text="Per-status breakdown of inbox reports.",
    )


class RecentDashboardEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_dashboards`."""

    id = serializers.IntegerField(help_text="Dashboard ID — pass to `dashboard-get` to pull the full payload.")
    name = serializers.CharField(allow_blank=True, help_text="Dashboard name (may be blank if unnamed).")
    last_accessed_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp of the most recent view in the PostHog UI.",
    )
    last_refresh = serializers.CharField(
        allow_null=True,
        help_text=(
            "ISO-8601 timestamp of the most recent data refresh. Distinct from access — "
            "a dashboard can be refreshed without anyone viewing it."
        ),
    )
    created_at = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp the dashboard was created.",
    )


class TopEventEntrySerializer(serializers.Serializer):
    """One row in `inventory.top_events`."""

    window_days = serializers.IntegerField(
        help_text=(
            "Rolling lookback window (in days) that every count and timestamp on this row "
            "is measured over — these are windowed figures, NOT lifetime totals. A capture "
            "gap can collapse a real, high-volume project's in-window counts to near-zero, "
            "so a thin `count` here does not by itself mean the project is low-volume: rule "
            "out an ingestion gap (compare against a trailing baseline via a direct "
            "`execute-sql`) before closing out a surface as unused."
        ),
    )
    event = serializers.CharField(help_text="Event name as captured.")
    count = serializers.IntegerField(
        help_text="Number of occurrences within the last `window_days` (windowed, not lifetime)."
    )
    distinct_users = serializers.IntegerField(
        help_text=(
            "`uniq(person_id)` over the window — reach. Distinguishes a high-count "
            "event firing on one power user from one firing on many users."
        ),
    )
    recent_24h_count = serializers.IntegerField(
        help_text=(
            "Count in just the last 24 hours. Compare to `count / window_days` to spot "
            "bursts: a ratio well above `1 / window_days` means the event is concentrated "
            "in the last day."
        ),
    )
    recent_24h_users = serializers.IntegerField(
        help_text=(
            "`uniq(person_id)` over just the last 24 hours. A burst across many "
            "users is qualitatively different from one user in a loop."
        ),
    )
    first_seen_in_window = serializers.CharField(
        allow_null=True,
        help_text=(
            "ISO-8601 timestamp of the earliest occurrence within the `window_days` window. "
            "Compare to the window start to spot new event types: close to `now` ⇒ likely "
            "new or recently bursting; close to the window edge ⇒ has been around at least "
            "that long (the window can't tell you when the event *truly* first appeared)."
        ),
    )
    last_seen_in_window = serializers.CharField(
        allow_null=True,
        help_text="ISO-8601 timestamp of the most recent occurrence within the `window_days` window.",
    )


class ProjectContextSerializer(serializers.Serializer):
    """`inventory.project_context` — free-form orientation about the project's product."""

    product_description = serializers.CharField(
        allow_null=True,
        allow_blank=False,
        help_text=(
            "Human-set product description on the project (max 1000 chars). When present, "
            'the most direct "what does this team\'s product do" answer. `null` when unset.'
        ),
    )
    app_urls = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Registered app URLs for this team (toolbar / replay). The team's actual "
            "product surface; complements `$pageview.$host` discovery via `read-data-schema`."
        ),
    )


# The per-entity `recent_*` sections below mirror the Pydantic models in
# `scout_harness/profile/schema.py` one-for-one (that schema is what the builder
# validates against on write; these serializers are what types the MCP/HTTP response).
# Keeping them as explicit nested serializers — rather than bare `JSONField` — is what
# makes the generated TS/Zod clients carry real shapes instead of `unknown`. When a
# section's shape changes in `schema.py`, update the matching serializer here too.


class ScopeActivityEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_activity.by_scope`."""

    scope = serializers.CharField(
        help_text="Activity-log scope (entity type), e.g. `FeatureFlag`, `Dashboard`, `Survey`."
    )
    edits = serializers.IntegerField(
        help_text="Total activity-log entries for this scope in the window (write velocity)."
    )
    users = serializers.IntegerField(help_text="Distinct users who edited this scope in the window.")
    last_edit = serializers.CharField(
        allow_null=True, help_text="ISO-8601 timestamp of the most recent edit in the window."
    )


class RecentActivitySerializer(serializers.Serializer):
    """`inventory.recent_activity` — per-scope counts off the activity log."""

    window_days = serializers.IntegerField(help_text="Lookback window in days the per-scope counts cover.")
    by_scope = serializers.ListField(
        child=ScopeActivityEntrySerializer(),
        help_text="Per-scope activity rows, busiest scope first. Triage which entity type the team has worked in lately.",
    )


class ReviewerCorrectionEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_reviewer_corrections.corrections`."""

    report_id = serializers.CharField(help_text="UUID of the report whose reviewers a human edited.")
    report_title = serializers.CharField(allow_null=True, help_text="Report title at the time of the edit.")
    before = serializers.ListField(
        child=serializers.CharField(), help_text="GitHub logins on the report before the human edit (lowercased)."
    )
    after = serializers.ListField(
        child=serializers.CharField(), help_text="GitHub logins on the report after the human edit (lowercased)."
    )
    removal_reason = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="Why the editor removed reviewers: wrong_area, already_covered, unavailable, or other.",
    )
    removal_reason_reviewers = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="The removed identities that `removal_reason` applies to.",
    )
    at = serializers.CharField(allow_null=True, help_text="ISO-8601 timestamp of the edit.")


class RecentReviewerCorrectionsSerializer(serializers.Serializer):
    """`inventory.recent_reviewer_corrections` — human edits to report reviewer lists."""

    window_days = serializers.IntegerField(help_text="Lookback window in days the corrections cover.")
    corrections = serializers.ListField(
        child=ReviewerCorrectionEntrySerializer(),
        help_text=(
            "Human reviewer edits, newest first. A human swapping a report's suggested "
            "reviewers is authoritative ownership precedent — route to who they chose."
        ),
    )


class RecentSurveyEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_surveys.recent`."""

    id = serializers.CharField(help_text="Survey UUID — pass to `survey-get` for full question shape.")
    name = serializers.CharField(allow_blank=True, help_text="Survey name (may be blank if unnamed).")
    type = serializers.CharField(help_text="Survey mode: `popover`, `widget`, `external_survey`, or `api`.")
    status = serializers.CharField(help_text="Derived status: `draft`, `running`, `stopped`, or `archived`.")
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentSurveysSerializer(serializers.Serializer):
    """`inventory.recent_surveys` — total + active count, plus the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total surveys on the team.")
    active_count = serializers.IntegerField(
        help_text="Surveys that are live (not archived, started, and not yet ended)."
    )
    recent = serializers.ListField(
        child=RecentSurveyEntrySerializer(),
        help_text="The 5 most recently updated surveys.",
    )


class RecentFeatureFlagEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_feature_flags.recent`."""

    id = serializers.IntegerField(help_text="Feature flag ID.")
    key = serializers.CharField(help_text="Flag key used in code (`posthog.isFeatureEnabled('<key>')`).")
    name = serializers.CharField(allow_blank=True, help_text="Human-set description; falls back to the key when blank.")
    active = serializers.BooleanField(
        help_text="Whether the flag is currently evaluating (a user could be hitting it)."
    )
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentFeatureFlagsSerializer(serializers.Serializer):
    """`inventory.recent_feature_flags` — total + active count, plus the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total non-deleted feature flags on the team.")
    active_count = serializers.IntegerField(help_text="Flags currently evaluating (`active=true`).")
    recent = serializers.ListField(
        child=RecentFeatureFlagEntrySerializer(),
        help_text="The 5 most recently updated non-deleted flags.",
    )


class RecentExperimentEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_experiments.recent`."""

    id = serializers.IntegerField(help_text="Experiment ID.")
    name = serializers.CharField(allow_blank=True, help_text="Experiment name.")
    status = serializers.CharField(help_text="Derived status: `draft`, `running`, `stopped`, or `archived`.")
    feature_flag_key = serializers.CharField(
        allow_null=True,
        help_text="Key of the experiment's feature flag — cross-ref into `recent_feature_flags`. Null if unlinked.",
    )
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentExperimentsSerializer(serializers.Serializer):
    """`inventory.recent_experiments` — total + currently-running count, plus the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total experiments on the team.")
    running_count = serializers.IntegerField(
        help_text="Experiments currently running (started, not ended, not archived).",
    )
    recent = serializers.ListField(
        child=RecentExperimentEntrySerializer(),
        help_text="The 5 most recently updated experiments.",
    )


class RecentAlertEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_alerts.recent`."""

    id = serializers.CharField(help_text="Alert configuration UUID.")
    name = serializers.CharField(allow_blank=True, help_text="Alert name.")
    enabled = serializers.BooleanField(help_text="Whether the alert is currently armed.")
    state = serializers.CharField(help_text="Alert state (e.g. `not_firing`, `firing`).")
    calculation_interval = serializers.CharField(
        allow_null=True,
        help_text="How often the alert is evaluated (e.g. `daily`, `hourly`); null if unset.",
    )
    insight_id = serializers.IntegerField(
        allow_null=True, help_text="ID of the insight the alert watches; null if none."
    )
    created_at = serializers.CharField(allow_null=True, help_text="ISO-8601 creation timestamp.")


class RecentAlertsSerializer(serializers.Serializer):
    """`inventory.recent_alerts` — total + currently-enabled count, plus the 5 most recently created."""

    total_count = serializers.IntegerField(help_text="Total insight alerts on the team.")
    enabled_count = serializers.IntegerField(help_text="Alerts currently armed (`enabled=true`).")
    recent = serializers.ListField(
        child=RecentAlertEntrySerializer(),
        help_text="The 5 most recently created alerts.",
    )


class RecentHogFunctionEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_hog_functions.recent`."""

    id = serializers.CharField(help_text="Hog function UUID.")
    name = serializers.CharField(allow_blank=True, help_text="Hog function name.")
    type = serializers.CharField(
        allow_null=True,
        help_text="Function type: `destination`, `transformation`, `site_app`, etc. Null if unset.",
    )
    kind = serializers.CharField(allow_null=True, help_text="Function kind sub-classifier; null if unset.")
    enabled = serializers.BooleanField(help_text="Whether the function is currently enabled.")
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentHogFunctionsSerializer(serializers.Serializer):
    """`inventory.recent_hog_functions` — total + enabled count, plus the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total non-deleted hog functions on the team.")
    enabled_count = serializers.IntegerField(help_text="Hog functions currently enabled (`enabled=true`).")
    recent = serializers.ListField(
        child=RecentHogFunctionEntrySerializer(),
        help_text="The 5 most recently updated hog functions.",
    )


class RecentHogFlowEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_hog_flows.recent`."""

    id = serializers.CharField(help_text="Hog flow UUID.")
    name = serializers.CharField(allow_blank=True, help_text="Hog flow name.")
    status = serializers.CharField(help_text="Flow lifecycle state (e.g. `draft`, `active`, `archived`).")
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentHogFlowsSerializer(serializers.Serializer):
    """`inventory.recent_hog_flows` — total + non-archived count, plus the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total hog flows on the team.")
    active_count = serializers.IntegerField(help_text="Hog flows that are not archived.")
    recent = serializers.ListField(
        child=RecentHogFlowEntrySerializer(),
        help_text="The 5 most recently updated hog flows.",
    )


class RecentNotebookEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_notebooks.recent`."""

    short_id = serializers.CharField(help_text="Notebook short ID — pass to the notebooks API to open it.")
    title = serializers.CharField(allow_blank=True, help_text="Notebook title (may be blank if untitled).")
    last_modified_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentNotebooksSerializer(serializers.Serializer):
    """`inventory.recent_notebooks` — total + the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total non-deleted notebooks on the team.")
    recent = serializers.ListField(
        child=RecentNotebookEntrySerializer(),
        help_text="The 5 most recently modified notebooks.",
    )


class RecentCohortEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_cohorts.recent`."""

    id = serializers.IntegerField(help_text="Cohort ID.")
    name = serializers.CharField(allow_blank=True, help_text="Cohort name.")
    is_static = serializers.BooleanField(
        help_text="True for a one-shot snapshot cohort; false for a dynamic-filter cohort."
    )
    count = serializers.IntegerField(
        allow_null=True,
        help_text="Membership size when last calculated; null if never calculated.",
    )
    created_at = serializers.CharField(allow_null=True, help_text="ISO-8601 creation timestamp.")


class RecentCohortsSerializer(serializers.Serializer):
    """`inventory.recent_cohorts` — total + the 5 most recently created."""

    total_count = serializers.IntegerField(help_text="Total non-deleted cohorts on the team.")
    recent = serializers.ListField(
        child=RecentCohortEntrySerializer(),
        help_text="The 5 most recently created cohorts.",
    )


class RecentActionEntrySerializer(serializers.Serializer):
    """One row in `inventory.recent_actions.recent`."""

    id = serializers.IntegerField(help_text="Action ID.")
    name = serializers.CharField(allow_blank=True, help_text="Action name.")
    updated_at = serializers.CharField(allow_null=True, help_text="ISO-8601 last-modified timestamp.")


class RecentActionsSerializer(serializers.Serializer):
    """`inventory.recent_actions` — total + the 5 most recently modified."""

    total_count = serializers.IntegerField(help_text="Total non-deleted actions on the team.")
    recent = serializers.ListField(
        child=RecentActionEntrySerializer(),
        help_text="The 5 most recently updated actions.",
    )


class ProjectProfileInventorySerializer(serializers.Serializer):
    """The deterministic inventory layer of a project profile.

    Read this to orient on the team's product mix, integrations, warehouse sources, signal
    coverage, and existing inbox surface in one tool call. Distinct from `SignalScratchpad`:
    profile is ground truth from authoritative tables; memory is agent inference.
    """

    project_context = ProjectContextSerializer(
        help_text="Free-form orientation: human-set product description + registered app URLs.",
    )
    products_in_use = serializers.ListField(
        child=serializers.CharField(),
        help_text="Product keys this team has completed onboarding for, sorted alphabetically.",
    )
    product_intents = serializers.ListField(
        child=ProductIntentEntrySerializer(),
        help_text="Products the team signaled intent to use; useful for spotting stuck onboardings.",
    )
    integrations = serializers.ListField(
        child=IntegrationEntrySerializer(),
        help_text="Connected integrations (kind + connection time only — config never surfaced).",
    )
    external_data_sources = serializers.ListField(
        child=ExternalDataSourceEntrySerializer(),
        help_text="Connected warehouse sources (excludes soft-deleted).",
    )
    signal_source_configs = SignalSourceConfigsBucketsSerializer(
        help_text="Signal source configs split into enabled / disabled buckets.",
    )
    emit_eligibility = EmitEligibilitySerializer(
        help_text=(
            "Whether scout findings can actually reach the inbox for this team — the org-level AI "
            "data-processing consent gate and the `signals_scout` source toggle, plus a one-line "
            "remediation pointer. Read at cold start to quick-close before doing throwaway work."
        ),
    )
    scout_fleet = ScoutFleetSerializer(
        help_text=(
            "The other scouts configured on this project, split into enabled / disabled, each with its "
            "cadence, dry-run posture, last run, and last emit. Read it to see who else is watching "
            "this project before investigating a surface a sibling already covers."
        ),
    )
    existing_inbox_reports = ExistingInboxReportsSerializer(
        help_text="Counts of reports already in the inbox, grouped by status.",
    )
    recent_activity = RecentActivitySerializer(
        help_text=(
            "Per-scope counts off the activity log over the recent-activity window — "
            "cross-cutting orientation across every entity type (surveys, feature flags, "
            "experiments, dashboards, insights, cohorts, notebooks, actions, etc.). Each "
            "scope reports `edits` (total log entries), `users` (distinct user count), "
            "and `last_edit` (ISO-8601). Use to triage which scope a team has been working "
            "in lately before drilling down via the per-entity readers or `advanced-activity-logs-list`."
        ),
    )
    recent_reviewer_corrections = RecentReviewerCorrectionsSerializer(
        help_text=(
            "Recent human edits to report reviewer lists (before/after GitHub logins). "
            "The strongest ownership precedent available — check it before setting "
            "`suggested_reviewers` and fold what it shows into `reviewer:` memory keys."
        ),
    )
    recent_dashboards = serializers.ListField(
        child=RecentDashboardEntrySerializer(),
        help_text=(
            "Up to 20 dashboards on this team sorted by `last_accessed_at` desc — "
            "what the team is currently looking at, not necessarily the most-trafficked. "
            "We don't have per-dashboard view counts in Postgres, only the timestamp of "
            "the most recent access."
        ),
    )
    recent_surveys = RecentSurveysSerializer(
        help_text=(
            "Surveys orientation: total + active count, plus the 5 most recently updated "
            "surveys with id, name, type, status (draft / running / stopped / archived), and updated_at."
        ),
    )
    recent_feature_flags = RecentFeatureFlagsSerializer(
        help_text=(
            "Feature flag orientation: total + active count, plus the 5 most recently "
            "updated non-deleted flags with id, key, name, active, and updated_at."
        ),
    )
    recent_experiments = RecentExperimentsSerializer(
        help_text=(
            "Experiment orientation: total + running count, plus the 5 most recently "
            "updated experiments. The feature_flag_key on each row lets the scout correlate "
            "experiments with the `recent_feature_flags` section."
        ),
    )
    recent_alerts = RecentAlertsSerializer(
        help_text=(
            "Alert orientation: total + enabled count, plus the 5 most recently created "
            "alerts with their state and threshold metadata."
        ),
    )
    recent_hog_functions = RecentHogFunctionsSerializer(
        help_text=(
            "Hog function orientation: total + enabled count, plus the 5 most recently "
            "updated destinations / transformations the team has wired up via the CDP pipelines."
        ),
    )
    recent_hog_flows = RecentHogFlowsSerializer(
        help_text=(
            "Hog flow orientation: total + non-archived count, plus the 5 most recently updated automation flows."
        ),
    )
    recent_notebooks = RecentNotebooksSerializer(
        help_text=(
            "Notebook orientation: total + the 5 most recently modified notebooks — "
            "useful signal for what the team has been investigating."
        ),
    )
    recent_cohorts = RecentCohortsSerializer(
        help_text="Cohort orientation: total + the 5 most recently created cohorts on the team.",
    )
    recent_actions = RecentActionsSerializer(
        help_text=(
            "Action orientation: total + the 5 most recently updated actions — useful to "
            "anchor agent reasoning about what the team treats as a meaningful interaction."
        ),
    )
    top_events = serializers.ListField(
        child=TopEventEntrySerializer(),
        allow_null=True,
        help_text=(
            "Top ~50 events by count over a recent rolling window (each row carries "
            "`window_days`), with first/last seen timestamps within that window. These "
            "are WINDOWED counts, not lifetime totals: a capture gap can collapse a "
            "real, high-volume project's counts to near-zero here, so rule out an "
            "ingestion gap (compare against a trailing baseline via a direct "
            "`execute-sql`) before reading thinness as a genuinely low-volume project. "
            "`null` if the underlying ClickHouse query failed or timed out (distinct "
            "from `[]`, which means the team has no captures in the window). Use the gap "
            "between `first_seen_in_window` and `now` to spot new event types or recent "
            "bursts."
        ),
    )


class ProjectProfilePayloadSerializer(serializers.Serializer):
    """Top-level `payload` shape on a `SignalProjectProfile` row.

    Carries `inventory` only.
    """

    inventory = ProjectProfileInventorySerializer(help_text="Deterministic snapshot of what's true about the project.")


class ProjectProfileSummarySerializer(serializers.Serializer):
    """The compact envelope returned ahead of the verbose `payload`.

    Both sections are repeated from `payload.inventory`. They lead the response because a
    client that truncates a long tool result keeps the prefix, and these are the two things a
    scout has to know before it does anything: whether its output can reach the inbox at all,
    and what is already there. Read `summary` rather than digging for the same keys inside
    `payload.inventory`, because it is the same data and it is guaranteed to be in the part you
    received.
    """

    emit_eligibility = EmitEligibilitySerializer(
        allow_null=True,
        help_text=(
            "The delivery gate: whether scout findings can reach the inbox for this team, with a "
            "one-line `remediation` when they cannot. Check `can_emit` before investigating "
            "anything, because when it is False every emit is silently dropped. Null only for a stored "
            "profile built before this section existed, which the caller should treat as unknown "
            "rather than as permission to emit."
        ),
    )
    existing_inbox_reports = ExistingInboxReportsSerializer(
        allow_null=True,
        help_text=(
            "Counts of reports already in the inbox, grouped by status, which is what a new finding "
            "would be deduped against. Null for a stored profile built before this section existed."
        ),
    )


class ProjectProfileQuerySerializer(serializers.Serializer):
    """Query parameters for the `current` action on `SignalProjectProfileViewSet`."""

    summary_only = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "When true, respond with the cache metadata and the `summary` envelope only, and omit "
            "`payload` entirely. Use it when you need the emit gate and the inbox counts but not "
            "the full inventory. The full profile runs to tens of kilobytes, which a client can "
            "truncate. Costs nothing extra: the profile is read or built the same way either way."
        ),
    )
    force_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "When true, skip the cache and rebuild the profile from authoritative sources before "
            "responding. Use after seeding events, importing data, or any other change the caller "
            "knows just landed but hasn't surfaced through natural cache expiry yet. Honored only "
            "for the internal scout token — public read callers get the cached profile regardless. "
            "Concurrent forced rebuilds are serialized by the team-keyed advisory lock — at most "
            "one extra `build_inventory` per simultaneous request."
        ),
    )
    run_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "The run whose scout's write posture `emit_eligibility` should answer for. A scout "
            "sandbox never needs this: its token is bound to the task that dispatched the run, and "
            "that binding is what the endpoint reads, so it wins over any value passed here. Pass it "
            "to inspect one scout's effective eligibility from outside a run — a run id from another "
            "project is ignored."
        ),
    )


class ProjectProfileSerializer(serializers.Serializer):
    """Wire shape for the project profile returned by `signals-scout-harness-project-profile-list`.

    Read this once at the start of a run (after `skill-get`) to orient on the team. Cache
    is per-team with a soft TTL (`PROFILE_TTL`). The internal scout token gets a fresh
    profile, built on a stale cache or `force_refresh=true`. Other callers get the newest
    stored profile, with `stale=true` when it is past `expires_at`.

    `summary` leads the response and `payload` trails it: the inventory runs to tens of
    kilobytes, so a client that truncates a long tool result would otherwise cut off the emit
    gate the scout has to read before doing any work.
    """

    summary = ProjectProfileSummarySerializer(
        help_text=(
            "Compact envelope repeating the emit gate and the inbox report counts from "
            "`payload.inventory`. Declared first so it survives a truncated response."
        ),
    )
    profile_id = serializers.CharField(help_text="UUID of the `SignalProjectProfile` row.")
    computed_at = serializers.CharField(help_text="ISO-8601 timestamp the profile was built.")
    expires_at = serializers.CharField(help_text="ISO-8601 timestamp after which the profile is considered stale.")
    stale = serializers.BooleanField(
        help_text=(
            "True when the profile is past `expires_at`. Only read-only callers get a stale profile. "
            "Read `computed_at` to see how old it is, and verify a detail live when its age matters."
        ),
    )
    source_version = serializers.CharField(
        help_text="Schema version of the inventory builder. Bumps invalidate older cached rows.",
    )
    payload = ProjectProfilePayloadSerializer(
        required=False,
        help_text="Structured profile content. v1 has `inventory` only. Omitted when `summary_only=true`.",
    )


# --- Scout config ----------------------------------------------------------


# A Slack member target: the member ID alone, or the picker's `U0123ABC456|@display name` composite.
SLACK_MEMBER_TARGET_RE = r"^[UW][A-Z0-9]{4,}\s*(\|.*)?$"
SLACK_MEMBER_TARGET_ERROR = (
    "Expected a Slack member ID starting with U or W, e.g. `U0123ABC456` or `U0123ABC456|@name`."
)


_SCOUT_SLACK_THREAD_REPORTS_HELP = (
    "When true, post a report as a thread: a short lead in the channel and the rest split "
    "into replies at the summary's section labels, which can be Markdown headings or bold "
    "labels. Keeps a long summary from being clipped at Slack's section limit. On by "
    "default; set it false to post a single message, which can truncate a long summary. "
    "It does not change how findings post."
)


class SignalScoutSlackDestinationSerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(
        min_value=1,
        help_text="ID of the Slack integration whose bot posts this scout's findings and reports.",
    )
    channel = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=False,
        max_length=255,
        trim_whitespace=True,
        help_text=(
            "Slack channel target in the channel picker's `channel_id|#channel-name` format. "
            "Null while choosing a channel; no messages are sent until a channel or user is set."
        ),
    )
    users = serializers.ListField(
        # The pattern reaches the OpenAPI schema (unlike `validate_users` below, which stays the
        # authority), so generated MCP/Zod clients reject a handle or channel id before the API 400s.
        child=serializers.RegexField(
            SLACK_MEMBER_TARGET_RE,
            allow_blank=False,
            max_length=255,
            trim_whitespace=True,
            error_messages={"invalid": SLACK_MEMBER_TARGET_ERROR},
        ),
        required=False,
        allow_null=True,
        allow_empty=False,
        # `allow_empty` alone doesn't reach the OpenAPI schema; `min_length` emits `minItems: 1` so
        # generated MCP/Zod clients can't construct an empty list the API would 400.
        min_length=1,
        max_length=MAX_SCOUT_SLACK_DM_TARGETS,
        help_text=(
            "Slack members to send output to as direct messages, each in `member_id|@display-name` format "
            "(a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the "
            f"PostHog app; at most {MAX_SCOUT_SLACK_DM_TARGETS}. Set either this or `channel`, not both. "
            "Useful for personal scouts where a DM beats a channel."
        ),
    )

    thread_reports = serializers.BooleanField(
        required=False,
        default=True,
        help_text=_SCOUT_SLACK_THREAD_REPORTS_HELP,
    )

    def validate_users(self, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        deduped: list[str] = []
        seen_ids: set[str] = set()
        for target in value:
            member_id = channel_id_from_target(target)
            if not re.fullmatch(r"[UW][A-Z0-9]{4,}", member_id):
                raise serializers.ValidationError(
                    f"{target!r} is not a Slack member target. Expected a member ID starting with U or W, "
                    "e.g. `U0123ABC456` or `U0123ABC456|@name`."
                )
            if member_id in seen_ids:
                continue
            seen_ids.add(member_id)
            deduped.append(target)
        return deduped

    def validate(self, attrs: dict) -> dict:
        if attrs.get("channel") and attrs.get("users"):
            raise serializers.ValidationError("Set either `channel` or `users`, not both.")
        return attrs


class SignalScoutSlackDestinationUpdateSerializer(SignalScoutSlackDestinationSerializer):
    thread_reports = serializers.BooleanField(
        required=False,
        help_text=_SCOUT_SLACK_THREAD_REPORTS_HELP,
    )


class SignalScoutWebhookDestinationSerializer(serializers.Serializer):
    hog_function_id = serializers.CharField(
        help_text=(
            "Id of the CDP destination delivering this scout's reports. Set by the product that "
            "provisioned it, so it can find that destination again to update or remove it."
        )
    )


# Help text here is kept short on purpose: every scout config tool embeds this schema, and the MCP
# catalog caps each tool's input schema size.
class SignalScoutMessageTargetSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=SignalScoutMessageDelivery.TargetType.choices)
    user = serializers.CharField(required=False, max_length=255, help_text="Slack member ID, for `slack_dm`.")
    channel = serializers.CharField(
        required=False, max_length=255, help_text="Slack channel ID, for `slack_channel`. Never a shared channel."
    )

    def validate(self, attrs: dict) -> dict:
        # DRF skips required fields on a partial update, nested ones included, so check them here.
        if "type" not in attrs:
            raise serializers.ValidationError({"type": "This field is required."})
        if attrs["type"] == MESSAGE_TARGET_SLACK_DM:
            if not attrs.get("user") or attrs.get("channel"):
                raise serializers.ValidationError("A `slack_dm` target needs `user` and no `channel`.")
            if not re.match(SLACK_MEMBER_TARGET_RE, attrs["user"]):
                raise serializers.ValidationError({"user": SLACK_MEMBER_TARGET_ERROR})
            return {"type": MESSAGE_TARGET_SLACK_DM, "user": attrs["user"]}
        if not attrs.get("channel") or attrs.get("user"):
            raise serializers.ValidationError("A `slack_channel` target needs `channel` and no `user`.")
        if not re.match(SLACK_CHANNEL_TARGET_RE, attrs["channel"]):
            raise serializers.ValidationError(
                {"channel": "Expected a Slack channel ID such as `C0456DEF789` or `C0456DEF789|#name`."}
            )
        return {"type": MESSAGE_TARGET_SLACK_CHANNEL, "channel": attrs["channel"]}


class SignalScoutMessageRouteSerializer(serializers.Serializer):
    key = serializers.RegexField(
        ROUTE_KEY_RE,
        max_length=MAX_ROUTE_KEY_LENGTH,
        error_messages={"invalid": "Route keys are lowercase kebab-case slugs, e.g. `outside-team-change`."},
        help_text="Slug the scout names to send on this route.",
    )
    when = serializers.CharField(
        max_length=MAX_ROUTE_WHEN_LENGTH, help_text="When the scout should send, shown in its run prompt."
    )
    to = serializers.ListField(child=SignalScoutMessageTargetSerializer(), min_length=1, max_length=MAX_ROUTE_TARGETS)

    def validate(self, attrs: dict) -> dict:
        # DRF skips required fields on a partial update, nested ones included, so check them here.
        missing = [field for field in ("key", "when", "to") if field not in attrs]
        if missing:
            raise serializers.ValidationError(dict.fromkeys(missing, "This field is required."))
        return attrs


class SignalScoutOutputDestinationsSerializer(serializers.Serializer):
    slack = SignalScoutSlackDestinationSerializer(
        required=False,
        allow_null=True,
        help_text="Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery.",
    )
    webhook = SignalScoutWebhookDestinationSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "The CDP destination another product provisioned for this scout's reports. Null or "
            "omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the "
            "reference lives here so the owning product can manage the destination's lifecycle."
        ),
    )
    inbox = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to "
            "keep the reports this scout authors out of the inbox and its Slack notifications, for "
            "example for a digest scout read in Slack. Reports this scout only edits are not affected. "
            "An update that omits this key keeps the stored value."
        ),
    )

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data = super().to_representation(instance)
        # Configs stored before the key existed carry no `inbox`, and they list their reports.
        data["inbox"] = scout_lists_reports_in_inbox(instance)
        return data


class SignalScoutRoutedOutputDestinationsSerializer(SignalScoutOutputDestinationsSerializer):
    """Output destinations plus message routes. Only the config create and update paths take routes, so the
    scout and source-product create tools keep their schemas small."""

    messages = serializers.ListField(
        child=SignalScoutMessageRouteSerializer(),
        required=False,
        max_length=MAX_MESSAGE_ROUTES,
        help_text="Routes the scout may message on, through `slack.integration_id`. Omit to keep, `[]` to clear.",
    )

    def validate_messages(self, value: list[dict]) -> list[dict]:
        keys = [route["key"] for route in value]
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        if duplicates:
            raise serializers.ValidationError(f"Route keys must be unique within a scout: {', '.join(duplicates)}.")
        return value


class SignalScoutOutputDestinationsUpdateSerializer(SignalScoutRoutedOutputDestinationsSerializer):
    slack = SignalScoutSlackDestinationUpdateSerializer(
        required=False,
        allow_null=True,
        help_text="Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery.",
    )


def _slack_recipients(destinations: Any) -> set[tuple[int, str]]:
    """Every Slack channel or member a destinations value posts to, keyed on the posting integration:
    the report channel or members, and each message route target."""
    if not isinstance(destinations, dict) or not isinstance(destinations.get("slack"), dict):
        return set()
    slack = destinations["slack"]
    integration_id = slack.get("integration_id")
    targets = [slack.get("channel"), *(slack.get("users") or [])]
    for route in destinations.get("messages") or []:
        targets.extend(target.get("user") or target.get("channel") for target in route.get("to") or [])
    return {(integration_id, channel_id_from_target(target)) for target in targets if target}


def _assert_may_add_slack_recipients(value: dict, stored: Any, context: dict) -> None:
    """Delivery posts report titles and summaries, and a message describes a report, so a caller failing
    the `task` read bar on the canonical team must not add a Slack recipient. Keeping, narrowing or clearing
    the stored recipients stays open, so that member can still edit the scout's other fields."""
    if not _slack_recipients(value) - _slack_recipients(stored):
        return
    request = context.get("request")
    user = getattr(request, "user", None)
    get_team = context.get("get_team")
    team = get_team() if callable(get_team) else context.get("team")
    if (
        not isinstance(user, User)
        or not isinstance(team, Team)
        or not may_read_reports(user=user, team=team.parent_team or team)
    ):
        raise exceptions.PermissionDenied("Sending scout output to Slack needs access to inbox reports.")


def _validate_output_destinations(value: dict, context: dict, *, stored: Any) -> dict:
    # The webhook reference is a pointer the owning product manages, not a channel Signals delivers
    # to, so it carries none of the Slack checks below and survives a write that clears Slack.
    webhook = value.get("webhook") or None
    # Absent means "not supplied", which the update path reads to keep a stored opt-out.
    inbox = {"inbox": value["inbox"]} if "inbox" in value else {}
    # Kept when supplied, `[]` included: a second validation pass (the upsert path) reads an absent key
    # as "keep the stored routes", so dropping an explicit clear here would restore them. The update
    # path fills in the stored routes before this runs when the key is absent.
    messages = {"messages": value["messages"]} if "messages" in value else {}
    slack = value.get("slack")
    if slack is None:
        if value.get("messages"):
            raise serializers.ValidationError(
                {"messages": "Message routes need a Slack integration. Set `slack.integration_id` too."}
            )
        return {**({"webhook": webhook} if webhook else {}), **inbox, **messages}

    project_id = context.get("project_id")
    if not isinstance(project_id, int):
        raise RuntimeError("Scout config output destination validation requires project_id in its context")

    integration_id = slack["integration_id"]
    integration = find_project_slack_integration(integration_id=integration_id, project_id=project_id)
    if integration is None:
        raise serializers.ValidationError(
            {"slack": {"integration_id": "No Slack integration with this ID exists on this project."}}
        )

    request = context.get("request")
    if request is None:
        raise RuntimeError("Scout config output destination validation requires request in its context")

    key_scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    if key_scopes is not None and "*" not in key_scopes:
        if not any(scope in key_scopes for scope in ("integration:read", "integration:write")):
            raise InsufficientScope(["integration:read"])
        # Delivery pushes report titles/summaries to the channel — content the report API gates
        # behind `inbox` scope — so a scoped key without it must not be able to route that content
        # out via a destination.
        if scopes_missing_after_legacy_fallback(request, context.get("view"), key_scopes, ["inbox:read"]):
            raise InsufficientScope(["inbox:read"])

    validated = {"slack": slack, **({"webhook": webhook} if webhook else {}), **inbox, **messages}
    _assert_may_add_slack_recipients(validated, stored, context)
    return validated


_SCOUT_TAGS_HELP_TEXT = (
    'Free-form labels for grouping the fleet, e.g. `["revenue", "on-call"]`. Normalized to '
    "lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored "
    f"sorted; at most {SignalScoutConfig.MAX_TAGS} tags, each at most "
    f"{SignalScoutConfig.MAX_TAG_LENGTH} characters once normalized. Pass the full desired set — "
    "a write replaces the existing tags rather than merging into them. Filter the config list "
    "with the `tags` query parameter."
)


def _scout_tags_field() -> serializers.ListField:
    """Writable `tags` field shared by the update and create paths.

    Deliberately no `max_length` on the child: DRF would apply it to the raw string, before
    `slugify_tag` strips punctuation and collapses hyphen runs, so `"revenue!!!…"` would 400
    even though it stores as the 7-character `revenue`. The cap describes what is stored, so
    `_validate_scout_tags` enforces it after normalization — which is also the only way it can
    agree with the desktop editor, which shows the normalized tag as you type. Unbounded raw
    input is bounded by `DATA_UPLOAD_MAX_MEMORY_SIZE`, and the slug regexes are linear.
    """
    return serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        max_length=SignalScoutConfig.MAX_TAGS,
        help_text=_SCOUT_TAGS_HELP_TEXT,
    )


def _validate_scout_tags(value: list[str]) -> list[str]:
    """Normalize a caller-supplied tag list into the stored form.

    Unlike the emit path — which normalizes agent near-misses rather than spending a turn on a
    formatting 400 — a tag that survives normalization as nothing is an error here: a person who
    typed `!!!` into the tag box should be told it didn't take. Stored sorted and deduped so
    re-sending the same set in a different order is not a change, which keeps a no-op write out
    of the activity log.
    """
    normalized: set[str] = set()
    for raw in value:
        tag = slugify_tag(raw)
        if not tag:
            raise serializers.ValidationError(f"Tag {raw!r} is empty once normalized to a lowercase slug.")
        # Measured on the slug, not the raw input: what lands in the column is what the cap is
        # about, and the desktop editor checks the same thing.
        if len(tag) > SignalScoutConfig.MAX_TAG_LENGTH:
            raise serializers.ValidationError(
                f"Tag {raw!r} is {len(tag)} characters once normalized, over the "
                f"{SignalScoutConfig.MAX_TAG_LENGTH} limit."
            )
        normalized.add(tag)
    return sorted(normalized)


class SignalScoutConfigListQuerySerializer(serializers.Serializer):
    """Query parameters for the scout config list."""

    tags = serializers.CharField(
        required=False,
        help_text=(
            "Comma-separated tags, e.g. `revenue,on-call`. Returns the scouts carrying at least one "
            "of them. Values are normalized the same way stored tags are, so `On Call` matches "
            "`on-call`. Omit for the whole fleet."
        ),
    )

    search = serializers.CharField(
        required=False,
        help_text=(
            "Case-insensitive substring filter over a scout's display name and its skill name. A "
            "scout matches on either, so a person who knows the label and a caller who knows the "
            "identifier both find it. Omit for the whole fleet."
        ),
    )

    source_product = serializers.CharField(
        required=False,
        help_text=(
            "Returns only the scouts another product stood up for one of its own objects, e.g. `slack` for "
            "Slack channel scouts or `replay_vision` for Replay Vision scanner scouts. Omit for the whole fleet."
        ),
    )

    def validate_source_product(self, value: str) -> str:
        if value not in SIGNAL_SOURCE_PRODUCT_VALUES:
            raise serializers.ValidationError(f"`{value}` is not a source product.")
        return value

    def validate_tags(self, value: str) -> list[str]:
        tags = sorted({slug for raw in value.split(",") if (slug := slugify_tag(raw))})
        if not tags:
            raise serializers.ValidationError("No usable tags in the filter once normalized to lowercase slugs.")
        return tags

    def validate_search(self, value: str) -> str:
        return value.strip()


@extend_schema_field(OpenApiTypes.OBJECT)
class StructuredOutputSchemaField(serializers.JSONField):
    """A JSON Schema (draft 2020-12) as a JSON object. Free-form at the OpenAPI layer —
    it's a schema-about-data, so its own shape is only bounded by JSON Schema itself."""


_LIFECYCLE_LOCKED_HELP = (
    "Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access "
    "may pause, resume, switch the scout to dry run, or delete it. On, only the person the "
    "scout's runs act as or a project admin may do any of those, or change this flag. Use it on "
    "a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by "
    "people and by unattended agents alike, and a resume has to pass the project's enabled-scout "
    "maximum that a pause does not, so a bulk pause is not undone in one step. The lock never "
    "stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker."
)


_STRUCTURED_OUTPUT_SCHEMA_HELP = (
    "Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces "
    "via `scout-record-output` — e.g. a per-report quality judgment "
    '(`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, '
    '"reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). '
    'The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: '
    "the run prompt renders the schema and every submitted record is validated against it and recorded "
    "in the project as a `$scout_structured_output` event, queryable like any event. The channel also "
    "requires emit — a dry-run scout has nowhere to record to. "
    "Cardinality is the scout's call (one record per run, one per judged entity, ...). "
    "Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` "
    "scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs "
    "only the config write. Records validate against the schema in force when the run was dispatched."
)


def _refuse_clearing_shipped_schema(skill_name: str) -> None:
    """A null schema is what the canonical reconcile reads as "never seeded", so a clear on a
    canonical scout that ships one would be undone on the next coordinator tick and the channel
    would come back on. Send people to the two switches that stick instead."""
    if skill_name in canonical_skill_names() and canonical_structured_output_schema_for(skill_name):
        raise serializers.ValidationError(
            "This scout ships its structured output schema, so clearing it does not stick. To stop it "
            "recording, turn on the dry-run setting or disable the scout. To change what it records, "
            "set a schema of your own instead."
        )


def _validate_structured_output_schema(value: dict | None) -> dict | None:
    if value is None:
        return None
    try:
        return validate_structured_output_schema(value)
    except StructuredOutputSchemaError as exc:
        raise serializers.ValidationError(str(exc))


_SCOUT_CUSTOM_IMAGE_HELP = (
    "ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's "
    "default scout image, or the standard image when no default is set. Only the scout's author or a "
    "project admin can change it. Setting an image requires skill-authoring authorization (the "
    "`llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the "
    "standard image."
)


_SCOUT_MODEL_HELP = (
    "Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the "
    "platform's agent models; an invalid id is rejected with the available ones listed. Null keeps "
    "the default model, chosen by the platform. Early access: the pin can only be set on projects "
    "enrolled in the scout model preview, and only takes effect there. Set null to clear it."
)


_PRECHECK_QUERY_HELP = (
    "Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or "
    "one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no "
    "model call, and no run row. Any other result starts the run, and the scout reads the rows. A "
    "query error also starts the run. Use `{since}` (the start of the last run that ran, or when the "
    "scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events "
    "WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet "
    "it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate "
    "it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two "
    "scheduled runs, so a backstop can follow the schedule: `{since} < {now} - "
    "toIntervalMinute(greatest(1440, 2 * {interval_minutes}))` runs at least daily and never more "
    "often than every two intervals. "
    f"The query stops after {PRECHECK_TIMEOUT_S} seconds and reads at most {PRECHECK_MAX_ROWS} rows. "
    "Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default "
    "pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`."
)

_PRECHECK_DISABLED_HELP = (
    "True turns off the pre-check, both `precheck_query` and the default the skill ships, so every "
    "scheduled run starts. False (the default) uses `precheck_query`, or the skill default when that is null."
)


def _validate_precheck_query(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    query = value.strip()
    try:
        parse_precheck_query(query)
    except Exception as exc:
        raise serializers.ValidationError(f"The pre-check query is not a valid HogQL SELECT: {exc}")
    return query


def _validate_scout_model(value: str | None, context: dict, current: str | None = None) -> str | None:
    """Normalize a scout model pin, gate setting one on the `scouts-model-config` dogfood flag, and
    hold it to the platform's model catalog.

    Two writes stay ungated: clearing (null, or a blank string normalized to null), and re-sending
    the stored value unchanged — clients (MCP callers especially) resend whole config objects, and
    a stale pin must not block unrelated edits after a team leaves the preview.
    """
    if value is not None:
        value = value.strip() or None
    if value is None or value == current:
        return value
    get_team = context.get("get_team")
    # Some create paths pass a `team` object instead of the routed `get_team` lambda.
    team = get_team() if callable(get_team) else context.get("team")
    if not isinstance(team, Team) or not scout_model_config_enabled(team):
        raise serializers.ValidationError("Choosing a scout model is not available on this project yet.")
    catalog = scout_model_pin_catalog()
    if value not in catalog:
        raise serializers.ValidationError(f"Not an available model. Available models: {', '.join(sorted(catalog))}.")
    return value


# One scout should never need anywhere near this many external tools; the cap only bounds
# abuse of the JSON column.
MAX_SCOUT_MCP_GATEWAY_SERVERS = 100

_MCP_GATEWAY_SERVER_IDS_HELP = (
    "MCP gateway servers (by id) this scout's runs may use, chosen from the connections "
    "members shared to the whole team. Selection is per scout: an empty list gives the "
    "scout no MCP servers. Applies from the scout's next run."
)


def _mcp_gateway_server_ids_field(*, read_only: bool = False) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.UUIDField(),
        read_only=read_only,
        required=False,
        max_length=MAX_SCOUT_MCP_GATEWAY_SERVERS,
        help_text=_MCP_GATEWAY_SERVER_IDS_HELP,
    )


def _normalize_mcp_gateway_server_ids(value: list[UUID]) -> list[str]:
    # The JSON column stores canonical strings — UUID instances aren't JSON-serializable.
    return [str(server_id) for server_id in value]


# Matches the cap on a task's repositories: a scout's sandbox provisions through the same clone
# path, and every extra repo is another clone on every run.
MAX_SCOUT_REPOSITORIES = 10

_REPOSITORIES_HELP = (
    "GitHub repositories this scout clones into its sandbox, each in `organization/repo` format. "
    "Set them for a scout that reads code, so it can search the tree and run the project's own "
    "tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox "
    "without a checkout. The scout's GitHub access stays read-only either way, so a repository "
    f"listed here is never writable from a run. At most {MAX_SCOUT_REPOSITORIES}, each reachable "
    "through the project's GitHub connection. Applies from the scout's next run."
)


def _scout_repositories_field(*, read_only: bool = False) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(max_length=255),
        read_only=read_only,
        required=False,
        max_length=MAX_SCOUT_REPOSITORIES,
        help_text=_REPOSITORIES_HELP,
    )


# Serializer context key a caller sets after running `assert_scout_repositories_reachable` itself,
# so validation does not run it a second time. The config PATCH does this before it takes the row
# lock, because the check can call GitHub.
REPOSITORIES_REACHABILITY_CHECKED_CONTEXT_KEY = "scout_repositories_reachability_checked"


def _normalize_scout_repositories(value: list[str]) -> list[str]:
    repositories: list[str] = []
    for repository in value:
        normalized = repository.strip().lower()
        parts = normalized.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise serializers.ValidationError(f"'{repository}' must be in the format organization/repo.")
        if normalized in repositories:
            raise serializers.ValidationError(f"'{normalized}' is listed twice.")
        repositories.append(normalized)
    return repositories


def assert_scout_repositories_reachable(team: Team, repositories: list[str]) -> None:
    """Refuse any pinned repository the scout's runs could not clone.

    Checked against the installation a read-only sandbox token is minted from, which is the
    credential a scout run clones with. Anything else would accept a pin that only fails once the
    scout is already running. A team with no reachable GitHub connection can only pin nothing.
    May refresh the GitHub repository cache over the network, so keep it out of any transaction.
    """
    # Scout configs live on the canonical team and a run mints from that team's installation, so a
    # request that came in on a child environment is checked against the parent.
    team_id = team.parent_team_id or team.id
    integration_id = tasks_facade.readonly_github_integration_id(team_id)
    if integration_id is None:
        raise serializers.ValidationError("Connect GitHub to this project before pinning repositories to a scout.")
    inaccessible = tasks_facade.inaccessible_repositories_via_integration(team_id, integration_id, repositories)
    if inaccessible:
        raise serializers.ValidationError(
            f"Not reachable through this project's GitHub connection: {', '.join(inaccessible)}. "
            "Check the spelling, or add the repository to the project's GitHub installation."
        )


def validate_scout_repositories(value: list[str], context: dict, *, current: list[str] | None = None) -> list[str]:
    """Normalize pinned repositories and check they are reachable, unless nothing changed.

    A whole-config resend carries the stored list back unchanged, and a settings save or an MCP
    update does that on every write, so an unchanged list skips the GitHub-backed check.
    """
    repositories = _normalize_scout_repositories(value)
    if not repositories or context.get(REPOSITORIES_REACHABILITY_CHECKED_CONTEXT_KEY):
        return repositories
    if current is not None and repositories == [repository.lower() for repository in current]:
        return repositories
    get_team = context.get("get_team")
    # Some create paths pass a `team` object instead of the routed `get_team` lambda.
    team = get_team() if callable(get_team) else context.get("team")
    if not isinstance(team, Team):
        raise RuntimeError("Scout config repository validation requires team in its context")
    assert_scout_repositories_reachable(team, repositories)
    return repositories


# Sorted so the help text, the error message, and the picker all name the scopes in one order.
GRANTABLE_WRITE_SCOPES: list[str] = sorted(SCOUT_GRANTABLE_WRITE_SCOPES)

_WRITE_SCOPES_HELP = (
    "Write access granted to this one scout, as scope strings. The grantable set is "
    f"{', '.join(f'`{scope}`' for scope in GRANTABLE_WRITE_SCOPES)}. A new scout starts with "
    f"{', '.join(f'`{scope}`' for scope in sorted(SCOUT_DEFAULT_WRITE_SCOPES))} when this field is "
    "omitted. Empty means the scout reads the project and writes only its findings and its own "
    "memory. Each scope is project-wide, so a scout holding "
    "`dashboard:write` can change any dashboard in the project, not only ones it made. "
    "`ticket:write` lets the scout update tickets, manage saved views, and add private notes. "
    "Scouts cannot send public replies, compose emails, change existing notes, or change customer "
    "identity fields. Ticket changes can start workflows that message customers. "
    "`event_definition:write` lets the scout change the tags on event definitions and nothing else. "
    "`account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its "
    "notes are always tagged `scout` and with its skill name, and the account notes API refuses its "
    "deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. "
    "Grant only what this scout maintains. Only the person the scout's runs act as (whoever "
    "authored it) or a project admin can set it, and a scoped API key must itself carry each scope "
    "it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project "
    "member other than the author holds only the default scopes. Applies from the scout's next run."
)


def _write_scopes_field(*, read_only: bool = False) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(),
        read_only=read_only,
        required=False,
        max_length=len(GRANTABLE_WRITE_SCOPES),
        help_text=_WRITE_SCOPES_HELP,
    )


def _validate_write_scopes(value: list[str]) -> list[str]:
    """Reject anything outside the allowlist, then dedupe and sort what is left.

    This is the first of the two gates on a grant. It is the one a person sees, so the error
    names every grantable scope rather than only the rejected one. The second gate runs at mint
    time (`resolve_scopes`), which is what makes a hand-edited or since-narrowed grant harmless.

    Sorting means the activity log records a change only when the granted set changed, not every
    time a client resends the same scopes in a different order.
    """
    ungrantable = sorted(set(value) - SCOUT_GRANTABLE_WRITE_SCOPES)
    if ungrantable:
        raise serializers.ValidationError(
            f"Not grantable to a scout: {', '.join(ungrantable)}. "
            f"Grantable scopes are {', '.join(GRANTABLE_WRITE_SCOPES)}."
        )
    return sorted(set(value))


GRANTABLE_REPORT_ACTIONS: list[str] = sorted(kind.value for kind in SCOUT_GRANTABLE_REPORT_ACTIONS)

_REPORT_ACTIONS_HELP = (
    "Report actions this scout may start on inbox reports, from "
    f"{' and '.join(f'`{kind}`' for kind in GRANTABLE_REPORT_ACTIONS)}. Empty by default. A scout "
    "cannot send its own message with an action. Each action starts an agent run with "
    "the full access of the person the scout's runs act as, so only that person can add one. A project "
    "admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds "
    "the grant. Applies from the scout's next run."
)


def _report_actions_field(*, read_only: bool = False) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(),
        read_only=read_only,
        required=False,
        max_length=len(GRANTABLE_REPORT_ACTIONS),
        help_text=_REPORT_ACTIONS_HELP,
    )


def _validate_report_actions(value: list[str]) -> list[str]:
    ungrantable = sorted(set(value) - SCOUT_GRANTABLE_REPORT_ACTIONS)
    if ungrantable:
        raise serializers.ValidationError(
            f"Not grantable to a scout: {', '.join(ungrantable)}. "
            f"Grantable report actions are {', '.join(GRANTABLE_REPORT_ACTIONS)}."
        )
    return sorted(set(value))


def _max_report_actions_per_day_field(*, read_only: bool = False) -> serializers.IntegerField:
    return serializers.IntegerField(
        read_only=read_only,
        required=False,
        min_value=0,
        max_value=MAX_SCOUT_REPORT_ACTIONS_PER_DAY,
        help_text=(
            "Report actions this scout may start per rolling 24 hours, across all its runs. "
            f"Defaults to {DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY}. Only the person the scout's runs act as can "
            "raise it. A project admin can lower it."
        ),
    )


_MAX_MESSAGES_PER_DAY_HELP = (
    "Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. "
    "At most the project ceiling. Changing it needs skill editor access."
)
_COMBINE_MESSAGES_HELP = (
    "Whether a run's messages to the same Slack channel or member go out as one post, up to five messages "
    "a post. Null uses the default, which is on. Each message still counts toward `max_messages_per_day`."
)


_SPEND_LIMIT_USD_HELP = (
    "The most this scout may spend in its window, in USD. Null means no limit. The limit is soft: it is "
    "checked before each run starts and never during a run, so the scout can go over it by the cost of one "
    "run. Set it together with `spend_limit_window`, or set both to null."
)
_SPEND_LIMIT_WINDOW_HELP = (
    "The rolling window `spend_limit_usd` covers: `day` (the last 24 hours), `week` (the last 7 days), or "
    "`month` (the last 30 days). Set it together with `spend_limit_usd`, or set both to null."
)


def _spend_limit_usd_field(*, read_only: bool = False) -> serializers.DecimalField:
    return serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
        coerce_to_string=False,
        allow_null=True,
        required=False,
        read_only=read_only,
        help_text=_SPEND_LIMIT_USD_HELP,
    )


def _spend_limit_window_field(*, read_only: bool = False) -> serializers.ChoiceField:
    return serializers.ChoiceField(
        choices=SignalScoutConfig.SpendLimitWindow.choices,
        allow_null=True,
        required=False,
        read_only=read_only,
        help_text=_SPEND_LIMIT_WINDOW_HELP,
    )


def _message_cap_layers(context: dict[str, Any], team_id: int) -> list[dict]:
    # The layers come from the flag payload, so a list of configs reads it once rather than once per row.
    cache: dict[int, list[dict]] = context.setdefault("_message_cap_layers_by_team", {})
    if team_id not in cache:
        cache[team_id] = team_config_layers_for_team(team_id)
    return cache[team_id]


def _allowed_mcp_tools_field(*, read_only: bool = False) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(),
        required=False,
        read_only=read_only,
        allow_null=True,
        help_text=(
            "Exact MCP tool names selected for this scout, excluding its built-in run context tools. "
            "Null means no tool restriction; an empty list selects no additional tools. "
            "Write access is derived from selected write tools. Clearing to null preserves the last write scopes. "
            "Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag."
        ),
    )


def validate_allowed_mcp_tools(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    holdable = {
        entry.definition.name
        for entry in get_scout_tool_catalogue().tools
        if entry.holdable and entry.definition.name not in SCOUT_RUN_CONTEXT_TOOLS
    }
    rejected = sorted(set(value) - holdable)
    if rejected:
        raise serializers.ValidationError(
            f"Cannot select these scout tools: {', '.join(rejected)}. "
            "Choose holdable tools from the catalogue, excluding built-in run context tools."
        )
    return sorted(set(value))


class ScoutRole(models.TextChoices):
    SPECIALIST = "specialist", "specialist"
    OPERATIONAL = "operational", "operational"


class ScoutRunBilling(models.TextChoices):
    INCLUDED = "included", "included"
    BILLED = "billed", "billed"


class ScoutPrecheckQuerySource(models.TextChoices):
    CONFIG = "config", "config"
    SKILL_DEFAULT = "skill_default", "skill_default"
    OFF = "off", "off"


class ScoutDeprecationPhase(models.TextChoices):
    ANNOUNCED = "announced", "announced"
    RETIRED = "retired", "retired"


class ScoutDeprecationSerializer(serializers.Serializer):
    """What PostHog has said about retiring this scout, for the chip and the banner to render."""

    phase = serializers.ChoiceField(
        choices=ScoutDeprecationPhase.choices,
        help_text=(
            "How far the retirement has got: `announced` while the scout still runs, `retired` "
            "once its sunset has passed. A retired scout is paused and does not run again."
        ),
    )
    reason = serializers.CharField(
        help_text="Why PostHog is retiring the scout, written to be shown to a person as-is."
    )
    superseded_by = serializers.CharField(
        allow_blank=True,
        help_text="Skill name of the scout that takes over, or blank when nothing replaces it.",
    )
    sunset_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the scout stops running. Null means the next fleet reconcile retires it.",
    )


class SignalScoutConfigSerializer(serializers.ModelSerializer):
    """Read shape for a per-(team, skill) scout config.

    One row per scout skill on the team. The coordinator auto-creates a row
    when it discovers a scout skill; this serializer lets agents tune the row.
    """

    skill_name = serializers.CharField(
        read_only=True,
        help_text="The skill this config controls as a scout. Set at creation, not editable.",
    )
    description = serializers.SerializerMethodField(
        help_text=(
            "Human-readable summary of what this scout investigates, sourced from the scout "
            "skill's `description` metadata. Use it for a quick steer on the scout's focus "
            "without loading the full skill body. Empty if the skill is not currently present "
            "on the team or carries no description."
        ),
    )
    scout_origin = serializers.SerializerMethodField(
        help_text=(
            "Where this scout came from: `canonical` for a scout PostHog ships and maintains "
            "(seeded from `products/signals/skills/`), or `custom` for one a team hand-authored "
            "on this project. Use it to badge built-in vs custom scouts instead of a hardcoded "
            "name list. Defaults to `custom` if the skill is not currently present on the team."
        ),
    )
    scout_role = serializers.SerializerMethodField(
        help_text=(
            "What this scout is to the harness: `specialist` for one that watches a product "
            "surface, or `operational` for one PostHog ships to watch the self-driving system "
            "itself. An operational scout is exempt from the inactivity sweep and from the "
            "enabled-scout cap, and is not a scout a project should delete. Always `specialist` "
            "for a custom scout."
        ),
    )
    run_billing = serializers.SerializerMethodField(
        help_text=(
            "Whether this scout's runs cost the project credits: `included` for a scout PostHog runs "
            "at no charge, or `billed` for one whose runs are charged. A scout is `included` when it is "
            "a PostHog system scout, such as an operational one, and the project has not edited it. "
            "Editing an `included` scout makes it `billed`, like a custom scout. Pausing an `included` "
            "scout saves the project nothing, so do not pause one to cut cost."
        ),
    )
    deprecation = serializers.SerializerMethodField(
        help_text=(
            "Set when PostHog is retiring this scout, and null otherwise. Carries the phase, the "
            "reason to show, what replaces the scout, and when it stops running. Only a canonical "
            "scout the project has not edited is ever marked: a project's own copy keeps running "
            "and reads as null."
        ),
    )
    owners = serializers.SerializerMethodField(
        help_text=(
            "Who answers for this scout, seed-creator first. Ownership is recorded on the scout's "
            "skill rather than on this config, so editing the skill or toggling the scout leaves it "
            "unchanged. Reports the scout files suggest these people as reviewers. Prefer this over "
            "`created_by`-style fields, which only say who last flipped a switch. Empty when nobody "
            "owns the scout, when the owners are no longer members with access to the project, or "
            "when the caller is a scout sandbox token: owners are member PII, and a scout reads "
            "them through the skill API instead."
        ),
    )
    enabled = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether this scout runs on its schedule. Disabled scouts are skipped by the coordinator. "
            "Derived from `status`: true for `active` and `pending_pause`, false for the paused statuses."
        ),
    )
    status = serializers.ChoiceField(
        choices=SignalScoutConfig.Status.choices,
        read_only=True,
        help_text=(
            "Lifecycle status. `active`: runs on its schedule. `pending_pause`: still running, but "
            "flagged by the system to pause soon unless something changes (any config edit clears it). "
            "`paused_by_system`: paused automatically, see `pause_reason`; set `enabled=true` to resume. "
            "`paused_by_user`: switched off by a person and never resumed automatically."
        ),
    )
    pause_reason = serializers.ChoiceField(
        choices=SignalScoutConfig.PauseReason.choices,
        read_only=True,
        allow_null=True,
        help_text=(
            "Why the system paused (or warned) this scout: `no_output` (it emitted nothing over the "
            "evaluation window), `ignored` (no person engaged with its reports — no view, rating, "
            "note, dismissal, or resolution), `repeated_failures` (consecutive failed runs), `retired` "
            "(PostHog retired the scout), or `background_removed` (the background lane stopped "
            "managing the scout). Null unless `status` is `pending_pause` or `paused_by_system`."
        ),
    )
    managed_by = serializers.ChoiceField(
        choices=SignalScoutConfig.ManagedBy.choices,
        read_only=True,
        help_text=(
            "Who controls this scout now. `team`: a person set it up or has changed it. "
            "`background`: PostHog runs it in the background and no person has edited it yet. Any "
            "edit through this API changes `background` to `team`."
        ),
    )
    emit = serializers.BooleanField(
        read_only=True,
        help_text="Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing.",
    )
    run_interval_minutes = serializers.IntegerField(
        read_only=True,
        min_value=30,
        max_value=43200,
        help_text="Minutes between runs (30–43200). The scout runs once this interval has elapsed since its last run.",
    )
    run_cron_schedule = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Optional five-field cron expression evaluated in the project timezone, e.g. '30 9 * * *'. "
            "Takes precedence over `run_interval_minutes` when set. Null means the rolling interval schedule."
        ),
    )
    source_product = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="The product that stood this scout up for one of its own objects. Null when a person created it.",
    )
    source_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Id of the owning object in `source_product`, e.g. a Replay Vision scanner id.",
    )
    output_destinations = SignalScoutRoutedOutputDestinationsSerializer(
        read_only=True,
        help_text="Destinations that receive each finding or report this scout emits. Empty when none is configured.",
    )
    structured_output_schema = StructuredOutputSchemaField(
        read_only=True,
        allow_null=True,
        help_text=_STRUCTURED_OUTPUT_SCHEMA_HELP,
    )
    network_access = serializers.ChoiceField(
        choices=SignalScoutConfig.NetworkAccess.choices,
        read_only=True,
        help_text=(
            "What the scout's sandbox can reach over the network while it runs. `trusted` (the "
            "default) restricts runs to the platform's trusted-domain allowlist (PostHog, GitHub, "
            "common package registries). `full` lets the scout reach any site, for skills that read "
            "external sources such as documentation or papers."
        ),
    )
    model = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=_SCOUT_MODEL_HELP,
    )
    custom_image_id = serializers.UUIDField(read_only=True, allow_null=True, help_text=_SCOUT_CUSTOM_IMAGE_HELP)
    precheck_query = serializers.CharField(read_only=True, allow_null=True, help_text=_PRECHECK_QUERY_HELP)
    precheck_disabled = serializers.BooleanField(read_only=True, help_text=_PRECHECK_DISABLED_HELP)
    effective_precheck_query = serializers.SerializerMethodField(
        help_text=(
            "The pre-check query the next scheduled run uses: `precheck_query`, or the default the "
            "scout's skill ships. Null when no pre-check runs."
        ),
    )
    precheck_query_source = serializers.SerializerMethodField(
        help_text=(
            "Where `effective_precheck_query` comes from: `config` (this scout's `precheck_query`), "
            "`skill_default` (the default its skill ships), or `off` (no pre-check runs). `skill_default` "
            "with a null `effective_precheck_query` means the scout runs a built-in check in code."
        ),
    )
    last_run_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the coordinator last dispatched this scout. Null if it has never run.",
    )
    last_precheck_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When a scheduled run last evaluated this scout's pre-check. A skipped run writes no run "
            "row, so this stays recent while `last_run_at` ages. Null if no pre-check has run."
        ),
    )
    last_precheck_outcome = serializers.ChoiceField(
        choices=SignalScoutConfig.PrecheckOutcome.choices,
        read_only=True,
        allow_null=True,
        help_text=(
            "The outcome of the latest scheduled pre-check: `run` (the query found something new), "
            "`skip` (nothing new, so the run did not start), or `error` (the query failed and the run "
            "started). Null if no pre-check has run."
        ),
    )
    last_precheck_row_count = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            f"How many rows the latest scheduled pre-check returned, at most {PRECHECK_MAX_ROWS}. "
            "Null if no pre-check has run."
        ),
    )
    consecutive_failure_count = serializers.IntegerField(
        read_only=True,
        help_text=(
            "How many of this scout's runs have failed in a row. Back to 0 after a successful "
            "run or any config edit. At the failure limit the scout pauses itself (`status` "
            "becomes `paused_by_system` with `pause_reason` `repeated_failures`) and retries "
            "about once a day; a successful retry resumes it, and so does setting `enabled=true`."
        ),
    )
    status_changed_by = serializers.SerializerMethodField(
        help_text=(
            "Who last moved `status`, when a person did it through this API. Null for a system "
            "transition such as an automatic pause, for a row whose status never changed, and for "
            "a caller that may not read member identities. Pair it with `status` to say who turned "
            "a scout off, instead of only when it went off."
        ),
    )
    status_changed_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When `status` last changed. For `pending_pause` this is when the warning was issued "
            "(an `ignored` warning pauses about a week later unless someone engages with the scout's "
            "reports — opening one counts; a `no_output` warning only flags the scout); for the "
            "paused statuses it is when the scout was paused. Null if the status never changed."
        ),
    )
    updated_at = serializers.DateTimeField(
        read_only=True,
        help_text=(
            "When this config last changed: an edit through this API, or a status change the system "
            "made such as an automatic pause. A scheduled run does not bump it — the coordinator "
            "stamps `last_run_at` with a direct write — so this reads as when the scout was last "
            "tuned rather than when it last ran."
        ),
    )
    auto_pause_exempt = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether this scout is exempt from the inactivity sweep, meaning both the `ignored` "
            "pause and the `no_output` quiet warning. Set it on watchdog scouts whose value is "
            "staying quiet. Only ever set explicitly: re-enabling a swept scout instead grants a "
            "fresh grace window before the sweep may judge it again."
        ),
    )
    # Read through `tag_list`, not the column, so a pre-migration NULL reads as `[]`.
    # Deliberately neither read-only nor a method field: both mark `tags` `readOnly` in the
    # schema, which the generated TS clients emit as `readonly string[]` — not assignable to the
    # update body's `string[]`, so a caller handing a fetched config straight to the patch call
    # stops compiling. Every other read-only field here is a scalar, where `readonly` is
    # invisible; an array is where it bites. This serializer is response-only at every call site
    # (the write paths have their own serializers), so being writable-shaped costs nothing.
    tags = serializers.ListField(
        child=serializers.CharField(),
        source="tag_list",
        required=False,
        help_text=_SCOUT_TAGS_HELP_TEXT,
    )
    mcp_gateway_server_ids = _mcp_gateway_server_ids_field(read_only=True)
    # Writable-shaped for the same reason as `tags`: a read-only array serializes as
    # `readonly string[]`, which a client cannot hand straight back to the patch call.
    repositories = _scout_repositories_field()
    write_scopes = _write_scopes_field(read_only=True)
    report_actions = _report_actions_field(read_only=True)
    max_report_actions_per_day = _max_report_actions_per_day_field(read_only=True)
    max_messages_per_day = serializers.IntegerField(
        read_only=True, allow_null=True, help_text=_MAX_MESSAGES_PER_DAY_HELP
    )
    combine_messages = serializers.BooleanField(read_only=True, allow_null=True, help_text=_COMBINE_MESSAGES_HELP)
    message_cap = serializers.SerializerMethodField(
        help_text=(
            "The message limit this scout's runs apply in any 24 hours: `max_messages_per_day`, or the project "
            "default when it is null, capped at the project's ceiling."
        ),
    )
    message_cap_default = serializers.SerializerMethodField(
        help_text="The project default message limit, which applies while `max_messages_per_day` is null."
    )
    message_cap_ceiling = serializers.SerializerMethodField(
        help_text="The highest `max_messages_per_day` this project allows."
    )
    spend_limit_usd = _spend_limit_usd_field(read_only=True)
    spend_limit_window = _spend_limit_window_field(read_only=True)
    spend_in_window_usd = serializers.SerializerMethodField(
        help_text=(
            "What this scout spent in its current spend limit window, in USD. Null when no limit is set, "
            "or when spend limits are not available on this project."
        )
    )
    spend_limit_reached = serializers.SerializerMethodField(
        help_text=(
            "Whether this scout is at or over its spend limit. While it is, no new run starts, whether "
            "scheduled, from Run now, or from a workflow. The scout stays enabled and runs again when "
            "earlier spend leaves the window, or when the limit is raised or removed."
        )
    )
    spend_limit_resumes_at = serializers.SerializerMethodField(
        help_text=(
            "The earliest time this scout's spend in its window drops below its limit if it spends nothing "
            "more, so runs can start again. An estimate, because a run in progress can still add cost. Null "
            "when the scout is under its limit, has none, or spend limits are not available on this project."
        )
    )
    lifecycle_locked = serializers.BooleanField(read_only=True, help_text=_LIFECYCLE_LOCKED_HELP)
    allowed_mcp_tools = _allowed_mcp_tools_field(read_only=True)
    tool_preset = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Preset used to select the saved tool list, custom for an explicit list, or null when unrestricted.",
    )

    @extend_schema_field(OpenApiTypes.STR)
    def get_description(self, obj: SignalScoutConfig) -> str:
        # Resolved by the view into `skill_info` (skill_name -> _ScoutSkillInfo) so the
        # list endpoint stays a single LLMSkill query rather than one lookup per config row.
        info = (self.context.get("skill_info") or {}).get(obj.skill_name)
        return info.description if info else ""

    @extend_schema_field(serializers.ChoiceField(choices=ScoutOrigin.choices))
    def get_scout_origin(self, obj: SignalScoutConfig) -> str:
        # Same single-query `skill_info` map as `get_description`. Falls back to `custom` when
        # the skill row is absent — a config with no skill row isn't a canonical scout.
        info = (self.context.get("skill_info") or {}).get(obj.skill_name)
        return info.origin if info else "custom"

    @extend_schema_field(serializers.ChoiceField(choices=ScoutRole.choices))
    def get_scout_role(self, obj: SignalScoutConfig) -> str:
        # Same single-query `skill_info` map as `get_description`.
        info = (self.context.get("skill_info") or {}).get(obj.skill_name)
        return info.role if info else "specialist"

    @extend_schema_field(serializers.ChoiceField(choices=ScoutRunBilling.choices))
    def get_run_billing(self, obj: SignalScoutConfig) -> str:
        # The runner's own check, so the label cannot disagree with the charge. Only system scout
        # names reach the database, so a list costs a few queries at most.
        exempt = scout_skill_spend_exempt(obj.team_id, obj.skill_name, None)
        return ScoutRunBilling.INCLUDED.value if exempt else ScoutRunBilling.BILLED.value

    def _message_cap(self, obj: SignalScoutConfig) -> ScoutMessageCap:
        return resolve_scout_message_cap(obj.max_messages_per_day, _message_cap_layers(self.context, obj.team_id))

    @extend_schema_field(OpenApiTypes.INT)
    def get_message_cap(self, obj: SignalScoutConfig) -> int:
        return self._message_cap(obj).limit

    @extend_schema_field(OpenApiTypes.INT)
    def get_message_cap_default(self, obj: SignalScoutConfig) -> int:
        return self._message_cap(obj).default

    @extend_schema_field(OpenApiTypes.INT)
    def get_message_cap_ceiling(self, obj: SignalScoutConfig) -> int:
        return self._message_cap(obj).ceiling

    def _spend_limit_state(self, obj: SignalScoutConfig) -> ScoutSpendLimitState | None:
        if not has_spend_limit(obj):
            return None
        # A list reads the spend of every row with a limit in one query, on the first row that needs it.
        # A row with no state is cached too. With the flag off no row has one, and the batch must not be read again per row.
        cache: dict[Any, ScoutSpendLimitState | None] = self.context.setdefault("_spend_limit_states", {})
        if obj.pk not in cache:
            batch = [obj]
            if isinstance(self.parent, serializers.ListSerializer) and self.parent.instance is not None:
                batch += [row for row in self.parent.instance if row.pk != obj.pk and row.pk not in cache]
            states = spend_limit_states(batch, include_resumes_at=True)
            cache.update({row.pk: states.get(row.pk) for row in batch})
        return cache.get(obj.pk)

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_spend_in_window_usd(self, obj: SignalScoutConfig) -> float | None:
        state = self._spend_limit_state(obj)
        return round(float(state.spend_in_window_usd), 4) if state else None

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_spend_limit_reached(self, obj: SignalScoutConfig) -> bool:
        state = self._spend_limit_state(obj)
        return state.reached if state else False

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_spend_limit_resumes_at(self, obj: SignalScoutConfig) -> datetime | None:
        state = self._spend_limit_state(obj)
        return state.resumes_at if state else None

    def _effective_precheck(self, obj: SignalScoutConfig) -> EffectivePrecheck:
        # Two fields read it, and the skill default reads the flag payload, so resolve it once per row.
        cache: dict[Any, EffectivePrecheck] = self.context.setdefault("_effective_precheck_by_config", {})
        if obj.pk not in cache:
            cache[obj.pk] = resolve_effective_precheck(
                obj, is_canonical=self.get_scout_origin(obj) == ScoutOrigin.CANONICAL.value
            )
        return cache[obj.pk]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_effective_precheck_query(self, obj: SignalScoutConfig) -> str | None:
        return self._effective_precheck(obj).query

    @extend_schema_field(serializers.ChoiceField(choices=ScoutPrecheckQuerySource.choices))
    def get_precheck_query_source(self, obj: SignalScoutConfig) -> str:
        return self._effective_precheck(obj).source

    @extend_schema_field(ScoutDeprecationSerializer(allow_null=True))
    def get_deprecation(self, obj: SignalScoutConfig) -> dict[str, Any] | None:
        # Same single-query `skill_info` map as `get_description`. The marker is read off the
        # project's own skill row rather than from disk, so a scout the project forked — whose row
        # the sync stops writing — never reads as retiring.
        info = (self.context.get("skill_info") or {}).get(obj.skill_name)
        return info.deprecation if info else None

    @extend_schema_field(UserBasicSerializer(allow_null=True))
    def get_status_changed_by(self, obj: SignalScoutConfig) -> dict[str, Any] | None:
        # Member PII, so it rides the same gate `owners` does: a scout sandbox token reads the
        # roster through `scout-members-list`, and never learns who switched a scout off here.
        if not self.context.get("may_read_member_identities", False):
            return None
        actor = obj.status_changed_by
        return dict(UserBasicSerializer(actor).data) if actor else None

    @extend_schema_field(UserBasicSerializer(many=True))
    def get_owners(self, obj: SignalScoutConfig) -> list[dict[str, Any]]:
        # A scout joins to its skill by name, which is also the key `LLMSkillOwner` uses, so the
        # view resolves the whole fleet's owners in one query and passes the map through context
        # (see `scout_config_context`). Empty when a caller builds the serializer without it —
        # owners are then unknown, not absent, and no caller renders them on that path.
        owners = (self.context.get("owners_by_skill_name") or {}).get(obj.skill_name, [])
        return list(UserBasicSerializer(owners, many=True).data)

    class Meta:
        model = SignalScoutConfig
        fields = [
            "id",
            "skill_name",
            "description",
            "display_name",
            "scout_origin",
            "scout_role",
            "run_billing",
            "deprecation",
            "owners",
            "enabled",
            "status",
            "pause_reason",
            "managed_by",
            "emit",
            "run_interval_minutes",
            "run_cron_schedule",
            "output_destinations",
            "structured_output_schema",
            "network_access",
            "model",
            "custom_image_id",
            "mcp_gateway_server_ids",
            "repositories",
            "write_scopes",
            "report_actions",
            "max_report_actions_per_day",
            "max_messages_per_day",
            "combine_messages",
            "message_cap",
            "message_cap_default",
            "message_cap_ceiling",
            "spend_limit_usd",
            "spend_limit_window",
            "spend_in_window_usd",
            "spend_limit_reached",
            "spend_limit_resumes_at",
            "lifecycle_locked",
            "allowed_mcp_tools",
            "tool_preset",
            "precheck_query",
            "precheck_disabled",
            "effective_precheck_query",
            "precheck_query_source",
            "last_precheck_at",
            "last_precheck_outcome",
            "last_precheck_row_count",
            "last_run_at",
            "consecutive_failure_count",
            "status_changed_at",
            "status_changed_by",
            "auto_pause_exempt",
            "tags",
            "source_product",
            "source_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


def _validate_run_cron_schedule(value: str) -> str:
    expr = value.strip()
    if error := cron_schedule_error(expr):
        raise serializers.ValidationError(error)
    return expr


def _capture_auto_pause_reverted(
    config: SignalScoutConfig,
    *,
    reason: str | None,
    paused_at: datetime | None,
) -> None:
    """Emit the sweep's false-positive signal: a human re-enabled an inactivity-paused scout.

    `hours_since_pause` is the number to watch — a re-enable within a day of the pause means
    the sweep paused something someone still wanted, no complaint required. Companion to the
    `signals_scout_auto_paused` event the sweep itself emits.
    """
    try:
        organization = config.team.organization
        hours_since_pause = (
            round((timezone.now() - paused_at).total_seconds() / 3600, 1) if paused_at is not None else None
        )
        posthoganalytics.capture(
            event="signals_scout_auto_pause_reverted",
            distinct_id=str(organization.id),
            properties={
                "team_id": config.team_id,
                "organization_id": str(organization.id),
                "skill_name": config.skill_name,
                "pause_reason": reason,
                "hours_since_pause": hours_since_pause,
                "reverted_within_24h": hours_since_pause is not None and hours_since_pause <= 24,
            },
            groups=groups(organization=organization),
        )
    except Exception:
        logger.warning(
            "signals_scout: failed to capture auto-pause revert analytics event",
            team_id=config.team_id,
            skill_name=config.skill_name,
        )


class _ScoutConfigCapabilityFieldsMixin(serializers.Serializer):
    """What a scout may use, declared once for the create and the update body.

    Both paths write the same config columns, so a field that differed between them would let a
    scout be created with a capability its settings form could not show or edit.
    """

    model = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=200,
        help_text=_SCOUT_MODEL_HELP,
    )
    custom_image_id = serializers.UUIDField(required=False, allow_null=True, help_text=_SCOUT_CUSTOM_IMAGE_HELP)
    tags = _scout_tags_field()
    structured_output_schema = StructuredOutputSchemaField(
        required=False,
        allow_null=True,
        help_text=_STRUCTURED_OUTPUT_SCHEMA_HELP,
    )
    mcp_gateway_server_ids = _mcp_gateway_server_ids_field()
    repositories = _scout_repositories_field()
    write_scopes = _write_scopes_field()
    report_actions = _report_actions_field()
    max_report_actions_per_day = _max_report_actions_per_day_field()
    max_messages_per_day = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=32767, help_text=_MAX_MESSAGES_PER_DAY_HELP
    )
    combine_messages = serializers.BooleanField(required=False, allow_null=True, help_text=_COMBINE_MESSAGES_HELP)
    lifecycle_locked = serializers.BooleanField(required=False, help_text=_LIFECYCLE_LOCKED_HELP)
    allowed_mcp_tools = _allowed_mcp_tools_field()
    tool_preset = serializers.ChoiceField(
        choices=ToolPreset.choices,
        required=False,
        help_text=(
            "Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. "
            "Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag."
        ),
    )
    precheck_query = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        trim_whitespace=False,
        max_length=PRECHECK_MAX_QUERY_LENGTH,
        help_text=_PRECHECK_QUERY_HELP,
    )

    def validate_allowed_mcp_tools(self, value: list[str] | None) -> list[str] | None:
        return validate_allowed_mcp_tools(value)

    def validate_tool_preset(self, value: str) -> str:
        preset = next(preset for preset in get_scout_tool_catalogue().tool_presets if preset.name == value)
        validate_allowed_mcp_tools(list(preset.tools))
        return value

    def validate(self, attrs: dict) -> dict:
        if "allowed_mcp_tools" in attrs and "tool_preset" in attrs:
            raise serializers.ValidationError("Send either tool_preset or allowed_mcp_tools, not both.")
        return super().validate(attrs)

    def validate_run_cron_schedule(self, value: str | None) -> str | None:
        return _validate_run_cron_schedule(value) if value is not None else None

    def validate_tags(self, value: list[str]) -> list[str]:
        return _validate_scout_tags(value)

    def validate_model(self, value: str | None) -> str | None:
        return _validate_scout_model(value, self.context, current=self.instance.model if self.instance else None)

    def validate_structured_output_schema(self, value: dict | None) -> dict | None:
        if (
            value is None
            and isinstance(self.instance, SignalScoutConfig)
            and self.instance.structured_output_schema is not None
        ):
            _refuse_clearing_shipped_schema(self.instance.skill_name)
        return _validate_structured_output_schema(value)

    def validate_mcp_gateway_server_ids(self, value: list[UUID]) -> list[str]:
        return _normalize_mcp_gateway_server_ids(value)

    def validate_repositories(self, value: list[str]) -> list[str]:
        current = self.instance.repositories if isinstance(self.instance, SignalScoutConfig) else None
        return validate_scout_repositories(value, self.context, current=current)

    def validate_report_actions(self, value: list[str]) -> list[str]:
        return _validate_report_actions(value)

    def validate_write_scopes(self, value: list[str]) -> list[str]:
        return _validate_write_scopes(value)

    def validate_max_messages_per_day(self, value: int | None) -> int | None:
        if value is None:
            return value
        if isinstance(self.instance, SignalScoutConfig):
            # A stored value above a since-lowered ceiling is clamped at run time, so resending it must not block other edits.
            if value == self.instance.max_messages_per_day:
                return value
            team_id = self.instance.team_id
        else:
            get_team = self.context.get("get_team")
            # Some create paths pass a `team` object instead of the routed `get_team` lambda.
            team = get_team() if callable(get_team) else self.context["team"]
            team_id = team.parent_team_id or team.id
        ceiling = resolve_scout_message_cap(value, _message_cap_layers(self.context, team_id)).ceiling
        if value > ceiling:
            raise serializers.ValidationError(
                f"This project allows a scout at most {ceiling} messages a day. Set {ceiling} or less, or "
                "leave it empty to use the project default."
            )
        return value

    def validate_precheck_query(self, value: str | None) -> str | None:
        return _validate_precheck_query(value)


def _display_name_field() -> serializers.CharField:
    """The scout's label, as written. Separate from the skill name, which stays its identity."""
    return serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=True,
        max_length=SignalScoutConfig.MAX_DISPLAY_NAME_LENGTH,
        help_text=(
            "Name shown wherever people identify this scout, written however you want it — spaces, "
            "capitalization, and acronyms are kept as typed, and two scouts may share one. It does "
            "not change the scout's skill name, which stays its identity, so renaming a scout keeps "
            "its schedule, run history, notes, memory, and links. At most "
            f"{SignalScoutConfig.MAX_DISPLAY_NAME_LENGTH} characters; blank means the scout has no "
            "name of its own and is labelled from its skill name instead."
        ),
    )


class SignalScoutConfigUpdateSerializer(_ScoutConfigCapabilityFieldsMixin, serializers.ModelSerializer):
    """Editable display name, schedule, enablement, and emit posture for one scout config."""

    display_name = _display_name_field()
    precheck_disabled = serializers.BooleanField(required=False, help_text=_PRECHECK_DISABLED_HELP)
    enabled = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether this scout runs on its schedule. Disabled scouts are skipped by the coordinator. "
            "Turning this off records a user pause (`status` becomes `paused_by_user`, which the system "
            "never overrides); turning it on resumes the scout from any pause. Only a change of value "
            "is a lifecycle action: re-sending the current value leaves the existing status and its "
            "ownership untouched."
        ),
    )
    emit = serializers.BooleanField(
        required=False,
        help_text="Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing.",
    )
    run_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=30,
        max_value=43200,
        help_text="Minutes between runs (30–43200). Use 1440 for a daily schedule.",
    )
    run_cron_schedule = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=CRON_SCHEDULE_MAX_LENGTH,
        help_text=(
            "Optional five-field cron expression, e.g. '30 9 * * *' (daily at 09:30), '0 9,17 * * *' "
            "(twice daily), or '0 9 * * 1-5' (weekday mornings). Evaluated in the project timezone. "
            "Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes "
            "apart. Set null to return to the rolling interval schedule."
        ),
    )
    output_destinations = SignalScoutOutputDestinationsUpdateSerializer(
        required=False,
        help_text="Destinations that receive each finding or report this scout emits. Pass an empty object to disable delivery.",
    )
    network_access = serializers.ChoiceField(
        choices=SignalScoutConfig.NetworkAccess.choices,
        required=False,
        help_text=(
            "What the scout's sandbox can reach over the network while it runs. `trusted` (the "
            "default) restricts runs to the platform's trusted-domain allowlist (PostHog, GitHub, "
            "common package registries). Set `full` to let this scout reach any site, for skills "
            "that read external sources such as documentation or papers. Applies from the scout's "
            "next run."
        ),
    )
    auto_pause_exempt = serializers.BooleanField(
        required=False,
        help_text=(
            "Exempt this scout from the inactivity sweep, meaning both the `ignored` pause and the "
            "`no_output` quiet warning. Set it on watchdog scouts whose value is staying quiet."
        ),
    )

    spend_limit_usd = _spend_limit_usd_field()
    spend_limit_window = _spend_limit_window_field()

    suggestion_id = serializers.CharField(
        required=False,
        write_only=True,
        max_length=64,
        help_text=(
            "Optional id of the canonical scout suggestion this request turns on. It records that the "
            "scout came from that suggestion. An id this project's batch does not hold is ignored."
        ),
    )

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        if "spend_limit_usd" in attrs or "spend_limit_window" in attrs:
            stored = self.instance if isinstance(self.instance, SignalScoutConfig) else None
            limit = attrs.get("spend_limit_usd", stored.spend_limit_usd if stored else None)
            window = attrs.get("spend_limit_window", stored.spend_limit_window if stored else None)
            if (limit is None) != (window is None):
                raise serializers.ValidationError(
                    {
                        "spend_limit_usd" if limit is None else "spend_limit_window": (
                            "Set spend_limit_usd and spend_limit_window together, or set both to null."
                        )
                    }
                )
            # Clearing the limit and resending the stored pair stay open with the flag off, so a
            # project that leaves the preview can still remove a limit and edit other fields.
            changed = (limit, window) != (
                stored.spend_limit_usd if stored else None,
                stored.spend_limit_window if stored else None,
            )
            if limit is not None and changed:
                get_team = self.context.get("get_team")
                team = get_team() if callable(get_team) else self.context.get("team")
                if not isinstance(team, Team) or not scout_spend_limit_enabled(team):
                    raise serializers.ValidationError(
                        {"spend_limit_usd": "Scout spend limits are not available on this project yet."}
                    )
        return attrs

    def validate_output_destinations(self, value: dict) -> dict:
        stored = self.instance.output_destinations if isinstance(self.instance, SignalScoutConfig) else None
        if "messages" not in value and isinstance(stored, dict) and stored.get("messages"):
            value = {**value, "messages": stored["messages"]}
            # Turning Slack delivery off sends no `slack`. The kept routes send through the integration,
            # so it stays, without its channel or members: reports stop posting and the routes keep working.
            stored_slack = stored.get("slack")
            if value.get("slack") is None and isinstance(stored_slack, dict) and "integration_id" in stored_slack:
                value["slack"] = {"integration_id": stored_slack["integration_id"]}
        return _validate_output_destinations(value, self.context, stored=stored)

    def update(self, instance: SignalScoutConfig, validated_data: dict) -> SignalScoutConfig:
        if "auto_pause_exempt" in validated_data:
            validated_data["auto_pause_exempt_by_role"] = False
        output_destinations = validated_data.get("output_destinations")
        current_slack = instance.output_destinations.get("slack") if instance.output_destinations else None
        incoming_slack = output_destinations.get("slack") if output_destinations else None
        if (
            isinstance(current_slack, dict)
            and current_slack.get("thread_reports") is False
            and isinstance(incoming_slack, dict)
            and "thread_reports" not in incoming_slack
        ):
            incoming_slack["thread_reports"] = False
        if (
            isinstance(output_destinations, dict)
            and "inbox" not in output_destinations
            and not scout_lists_reports_in_inbox(instance.output_destinations)
        ):
            output_destinations["inbox"] = False
        # Re-anchor the coordinator's cron due-check only when the schedule actually changes —
        # an emit/enabled-only save must not defer an already-overdue scheduled run.
        schedule_fields = ("run_interval_minutes", "run_cron_schedule")
        if any(
            field in validated_data and validated_data[field] != getattr(instance, field) for field in schedule_fields
        ):
            validated_data["schedule_changed_at"] = timezone.now()
        # This serializer is the human write path, so it moves `status` through `enabled`:
        # false is a user pause the system must never override, true resumes from any pause.
        # Only a CHANGED `enabled` value is a lifecycle action — clients (MCP callers
        # especially) resend whole config objects, and a re-sent `enabled=false` on a
        # system-paused scout must not silently escalate it to a user pause the system may
        # never resume. Any other non-empty edit still clears a pending pause, since a human
        # tending the config is exactly the signal the warning exists to detect; an empty
        # PATCH is not an edit and must not count as human contact.
        # A human tending the config resets the breaker's evidence — the failure streak is stale
        # the moment someone acts on the lane. Lives here rather than in the viewsets so every
        # human write path (PATCH, and both POST upserts through `_upsert_scout_config`) gets it;
        # an empty write is not an edit and must not count. The pause itself (if the breaker
        # tripped) is a status and lifts only through `enabled=true` below or a successful probe,
        # both of which re-check the enabled-scout cap — an unrelated edit must not sidestep that.
        if validated_data and instance.consecutive_failure_count:
            validated_data["consecutive_failure_count"] = 0
        # A person who edits a background-managed scout takes it over, so the background coordinator
        # must not change or remove it after this. An empty write is not an edit.
        if validated_data and instance.managed_by == SignalScoutConfig.ManagedBy.BACKGROUND:
            if validated_data.get("enabled") is False and instance.enabled:
                request = self.context.get("request")
                user = getattr(request, "user", None)
                capture_background_scout_opted_out(
                    config=instance, user=user if isinstance(user, User) else None, action=OPT_OUT_DISABLED
                )
            validated_data["managed_by"] = SignalScoutConfig.ManagedBy.TEAM
        if "enabled" in validated_data and validated_data["enabled"] != instance.enabled:
            target = (
                SignalScoutConfig.Status.ACTIVE
                if validated_data["enabled"]
                else SignalScoutConfig.Status.PAUSED_BY_USER
            )
        elif validated_data and instance.status == SignalScoutConfig.Status.PENDING_PAUSE:
            target = SignalScoutConfig.Status.ACTIVE
        else:
            target = None
        reverted_reason = instance.pause_reason
        reverted_paused_at = instance.status_changed_at
        # Only feeds the revert metric below. A resume deliberately leaves `auto_pause_exempt`
        # alone: the move back to `active` re-anchors `in_cold_start_grace`, so the sweep
        # already waits a full fresh window and re-derives its verdict before judging the scout
        # again, and permanent immunity stays the explicit flag's choice.
        resumed_from_inactivity_pause = (
            target == SignalScoutConfig.Status.ACTIVE
            and instance.status == SignalScoutConfig.Status.PAUSED_BY_SYSTEM
            and instance.pause_reason in SignalScoutConfig.INACTIVITY_PAUSE_REASONS
        )
        if target is not None and target != instance.status:
            request = self.context.get("request")
            validated_data["status"] = target
            validated_data["pause_reason"] = None
            validated_data["status_changed_at"] = timezone.now()
            validated_data["status_changed_by"] = getattr(request, "user", None)
            if target == SignalScoutConfig.Status.ACTIVE:
                # Same rule as `transition_status_by_system`: a resume starts with a clean
                # failure streak, or the next failed run re-trips the breaker off stale evidence.
                validated_data["consecutive_failure_count"] = 0
        updated = super().update(instance, validated_data)
        if resumed_from_inactivity_pause:
            # The false-positive metric for the sweep: a re-enable soon after the pause means the
            # rule paused something someone still wanted. Best-effort — never fail the resume.
            _capture_auto_pause_reverted(updated, reason=reverted_reason, paused_at=reverted_paused_at)
        return updated

    class Meta:
        model = SignalScoutConfig
        fields = [
            "display_name",
            "enabled",
            "emit",
            "run_interval_minutes",
            "run_cron_schedule",
            "output_destinations",
            "structured_output_schema",
            "network_access",
            "model",
            "custom_image_id",
            "auto_pause_exempt",
            "tags",
            "mcp_gateway_server_ids",
            "repositories",
            "write_scopes",
            "report_actions",
            "max_report_actions_per_day",
            "max_messages_per_day",
            "combine_messages",
            "spend_limit_usd",
            "spend_limit_window",
            "precheck_query",
            "precheck_disabled",
            "suggestion_id",
            "lifecycle_locked",
            "allowed_mcp_tools",
            "tool_preset",
        ]


class SignalScoutConfigOptionsSerializer(_ScoutConfigCapabilityFieldsMixin, serializers.Serializer):
    """Schedule, enablement, and delivery options accepted while creating a scout."""

    enabled = serializers.BooleanField(
        required=False,
        help_text="Whether this scout runs on its schedule. Defaults to true.",
    )
    emit = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the scout writes findings to the inbox. False = dry-run: it runs and logs "
            "but emits nothing. Defaults to true."
        ),
    )
    run_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=30,
        max_value=43200,
        help_text="Minutes between runs (30–43200). Defaults to 1440 (every 24 hours).",
    )
    output_destinations = SignalScoutOutputDestinationsSerializer(
        required=False,
        help_text="Destinations that receive each finding or report this scout emits. Empty by default.",
    )
    network_access = serializers.ChoiceField(
        choices=SignalScoutConfig.NetworkAccess.choices,
        required=False,
        help_text=(
            "What the scout's sandbox can reach over the network while it runs. Defaults to "
            "`trusted`, the platform's trusted-domain allowlist (PostHog, GitHub, common package "
            "registries). Set `full` to let this scout reach any site, for skills that read "
            "external sources such as documentation or papers."
        ),
    )
    auto_pause_exempt = serializers.BooleanField(
        required=False,
        help_text=(
            "Exempt this scout from the inactivity pause, which otherwise switches off a scout that "
            "goes a fortnight without surfacing anything anyone engages with. Set it on watchdog "
            "scouts whose value is staying quiet. Defaults to false."
        ),
    )
    run_cron_schedule = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=CRON_SCHEDULE_MAX_LENGTH,
        help_text=(
            "Optional five-field cron expression, e.g. '30 9 * * *' (daily at 09:30), '0 9,17 * * *' "
            "(twice daily), or '0 9 * * 1-5' (weekday mornings). Evaluated in the project timezone. "
            "Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart."
        ),
    )

    def validate_output_destinations(self, value: dict) -> dict:
        context = self.context
        if not isinstance(context.get("project_id"), int):
            team = context.get("team")
            context = {**context, "project_id": getattr(team, "project_id", None)}
        return _validate_output_destinations(value, context, stored=self._stored_output_destinations())

    def _stored_output_destinations(self) -> dict | None:
        return None


class SignalScoutConfigCreateSerializer(SignalScoutConfigOptionsSerializer):
    """Request body for registering a scout config without waiting for the coordinator tick.

    Upsert keyed on `skill_name`: if the coordinator (or a concurrent caller) already
    registered the row, the provided tunables are applied to it instead.
    """

    display_name = _display_name_field()
    output_destinations = SignalScoutRoutedOutputDestinationsSerializer(
        required=False,
        help_text="Destinations that receive each finding or report this scout emits. Empty by default.",
    )
    skill_name = serializers.CharField(
        max_length=200,
        help_text=(
            "The skill to register a config for. Any valid skill name works — the config row is "
            "what makes a skill a scout. The skill must already exist on this project — author it "
            "via the skills store first."
        ),
    )

    def validate_skill_name(self, value: str) -> str:
        # The generic skill-name contract first, not the stricter contract the sibling create
        # serializer applies: this field names a skill the project already holds, and the harness
        # seeds the canonical scouts under names the bundled fleet also uses. Nothing downstream
        # re-checks it: the model column carries no validator, `create_skill` skips the pattern,
        # and the view's existence check only proves a row exists. It is also what keeps scout
        # names and the `pipeline:` note audiences disjoint (see `note_targets`).
        value = validate_skill_name_value(value)
        if error := reserved_scout_name_error(value):
            raise serializers.ValidationError(error)
        return value

    def _stored_output_destinations(self) -> dict | None:
        # This endpoint upserts, so a body that resends an existing scout's destinations adds no recipient.
        # The update pass in the view checks again against the locked row.
        skill_name = self.initial_data.get("skill_name") if isinstance(self.initial_data, dict) else None
        get_team = self.context.get("get_team")
        team = get_team() if callable(get_team) else None
        if not isinstance(skill_name, str) or not isinstance(team, Team):
            return None
        canonical_team = team.parent_team or team
        return (
            SignalScoutConfig.objects.for_team(canonical_team.id)
            .filter(skill_name=skill_name)
            .values_list("output_destinations", flat=True)
            .first()
        )


class ScoutPrecheckReason(models.TextChoices):
    ROWS = "rows"
    NO_ROWS = "no_rows"
    FALSE_VALUE = "false_value"
    QUERY_ERROR = "query_error"


class SignalScoutPrecheckTestRequestSerializer(serializers.Serializer):
    precheck_query = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        trim_whitespace=False,
        max_length=PRECHECK_MAX_QUERY_LENGTH,
        help_text=(
            "HogQL `SELECT` to try, with the same `{since}`, `{now}` and `{interval_minutes}` placeholders "
            "a saved pre-check gets. Omit it, or pass null or blank, to try the scout's effective query: "
            "its own `precheck_query`, or the default its skill ships."
        ),
    )

    def validate_precheck_query(self, value: str | None) -> str | None:
        return _validate_precheck_query(value)


class SignalScoutPrecheckTestSerializer(serializers.Serializer):
    would_run = serializers.BooleanField(
        help_text="Whether a scheduled run that started now would run the scout. False means it would skip the run."
    )
    reason = serializers.ChoiceField(
        choices=ScoutPrecheckReason.choices,
        help_text=(
            "Why: `rows` (the query found rows), `no_rows` (it found none, so the run is skipped), "
            "`false_value` (it returned one false value, so the run is skipped), or `query_error` (the "
            "query failed, so the run starts as if there were no pre-check)."
        ),
    )
    since = serializers.DateTimeField(
        help_text="The value bound to `{since}`: the start of the last run that ran, or when the scout was created."
    )
    now = serializers.DateTimeField(help_text="The value bound to `{now}`.")
    interval_minutes = serializers.IntegerField(
        help_text=(
            "The value bound to `{interval_minutes}`: the scout's rolling interval, or for a cron "
            "schedule the gap in minutes between the fire times around now."
        ),
    )
    row_count = serializers.IntegerField(
        help_text=f"How many rows the query returned, at most {PRECHECK_MAX_ROWS}.",
    )
    columns = serializers.ListField(
        child=serializers.CharField(),
        help_text="The column names of the result, in order.",
    )
    rows_text = serializers.CharField(
        help_text=(
            "The rows as the scout reads them: one JSON object per line, cut before the text passes "
            "the size limit. Empty when the query returned no rows or failed."
        ),
    )
    error = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why the query failed, when it failed. A syntax or schema error is given as written; other "
            "failures read as a general message. Null when the query ran."
        ),
    )
    acting_user = UserBasicSerializer(
        allow_null=True,
        read_only=True,
        help_text=(
            "The member scheduled runs check the query as, when that is not you. The test runs with your "
            "access, so a table you can read can still fail on a scheduled run, and the run then starts "
            "as if there were no pre-check. Null when scheduled runs check it as you."
        ),
    )


class SignalScoutCreateSerializer(serializers.Serializer):
    """Create a runnable custom scout and its config in one atomic request."""

    display_name = _display_name_field()
    name = serializers.CharField(
        required=False,
        max_length=64,
        help_text=(
            "Optional skill name for the scout — its permanent identifier, containing only "
            "lowercase letters, numbers, and hyphens. Omit it and one is generated from "
            "`display_name` (`My APM scout` becomes `my-apm-scout`), with a numeric suffix when "
            "that name is taken. Pass it to pick the identifier yourself, or to keep a client "
            "written before display names working unchanged. The `signals-scout-` prefix is "
            "optional."
        ),
    )
    description = serializers.CharField(
        max_length=SPEC_DESCRIPTION_MAX_LENGTH,
        help_text="Short description of the signal or behavior this scout investigates.",
    )
    body = serializers.CharField(
        trim_whitespace=False,
        help_text=(
            "Complete markdown prompt executed on every scout run. Include any project-specific signal names, "
            "thresholds, investigation steps, and report criteria here."
        ),
    )
    files = LLMSkillFileInputSerializer(
        many=True,
        required=False,
        help_text="Optional reference files bundled with the scout prompt.",
    )
    config = SignalScoutConfigOptionsSerializer(
        required=False,
        help_text=(
            "Optional schedule, enablement, dry-run posture, and delivery settings. Defaults to an enabled, "
            "emitting scout on the daily interval with no external destination."
        ),
    )
    suggestion_id = serializers.CharField(
        required=False,
        max_length=64,
        help_text=(
            "Optional id of the suggestion this scout was created from. The suggestion then stops "
            "being offered on this project. An id this project's batch does not hold is ignored."
        ),
    )

    def validate_name(self, value: str) -> str:
        value = validate_new_skill_name_value(value)
        if error := reserved_scout_name_error(value):
            raise serializers.ValidationError(error)
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # One of the two has to say what the scout is called. `name` alone is the pre-display-name
        # client; `display_name` alone is the modern one, and the slug is derived from it. The
        # error names `display_name` because that is the field a person fills in.
        if not attrs.get("name") and not attrs.get("display_name"):
            raise serializers.ValidationError({"display_name": "Give the scout a name."})
        return attrs

    def validate_body(self, value: str) -> str:
        return validate_skill_body_size(value)

    def validate_files(self, value: list[dict[str, str]]) -> list[dict[str, str]]:
        if len(value) > MAX_SKILL_FILE_COUNT:
            raise serializers.ValidationError(f"A scout may contain at most {MAX_SKILL_FILE_COUNT} files.")
        paths = [file["path"] for file in value]
        if len(paths) != len(set(paths)):
            raise serializers.ValidationError("Duplicate file paths are not allowed.")
        return value


class SignalScoutSkillSummarySerializer(serializers.ModelSerializer):
    allowed_tools = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text="Server-managed report tools granted to this scout.",
    )

    class Meta:
        model = LLMSkill
        fields = ["id", "name", "description", "version", "allowed_tools"]
        read_only_fields = fields


class SignalScoutCreateResponseSerializer(serializers.Serializer):
    created = serializers.BooleanField(
        help_text="True when this request created the missing scout skill or config; false when both already existed."
    )
    skill = SignalScoutSkillSummarySerializer()
    config = SignalScoutConfigSerializer()


class SignalScoutManualRunRequestSerializer(serializers.Serializer):
    """Request body for an on-demand (`run now`) scout dispatch.

    Every field is optional: a plain trigger sends no body at all.
    """

    note = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=MAX_RUN_NOTE_CHARS,
        help_text=(
            "Optional steering for this run only, such as 'focus on the checkout regression' or "
            "'skip the staging traffic today'. The agent reads it alongside the scout's durable "
            "notes and weighs it the same way: it directs attention, it never forces a finding. "
            "Use it instead of leaving a scout note that would also steer every later scheduled "
            "run. The note is kept on the run for history and is never read by another run. "
            "Because the agent reads it verbatim while holding privileged tools, a run that "
            "carries one needs `llm_skill:write` on top of `signal_scout:write`, plus editor "
            "access to skills, the same bar as leaving a note."
        ),
    )


class SignalScoutManualRunSerializer(serializers.Serializer):
    """Response for an on-demand (`run now`) scout dispatch.

    The run executes asynchronously on the Temporal worker, so there is no `SignalScoutRun`
    row yet at response time — the bridge row is created once the run's first turn starts.
    Poll the scout's runs (`scout-runs-list`) to see the resulting run and its findings.
    """

    skill_name = serializers.CharField(help_text="The `signals-scout-*` skill that was dispatched.")
    workflow_id = serializers.CharField(
        help_text=(
            "Temporal workflow id for the dispatched run. The run executes asynchronously; poll the "
            "scout's runs to see the resulting run row, its status, and any emitted findings."
        )
    )
    started = serializers.BooleanField(
        help_text="True when a new run was dispatched. The endpoint returns 409 instead when a run for this scout is already in progress."
    )


# --- Team metadata ---------------------------------------------------------


class ScoutLimitsSerializer(serializers.Serializer):
    """A team's enforced scout caps and current usage.

    These are the values the coordinator actually applies at dispatch (resolved per-team override →
    fleet-wide default → code constant), so the UI can show the real throttle rather than what a
    user thinks they configured.
    """

    max_runs_per_tick = serializers.IntegerField(
        help_text="Most scout runs the team can start in a single 30-minute coordinator tick."
    )
    max_runs_per_day = serializers.IntegerField(
        allow_null=True,
        help_text="Most scout runs the team can start per rolling 24 hours, or null when uncapped.",
    )
    runs_today = serializers.IntegerField(
        help_text="Scout runs the team has started in the trailing 24 hours.",
    )
    runs_remaining_today = serializers.IntegerField(
        allow_null=True,
        help_text="Runs still allowed in the trailing 24h window (max_runs_per_day − runs_today), or null when uncapped.",
    )
    max_enabled_scouts = serializers.IntegerField(
        help_text="Most scouts the project can have switched on at once. Enabling another past this is rejected.",
    )


class ScoutMetadataSerializer(serializers.Serializer):
    """Team-scoped scout metadata for the inbox / Code-app UIs: enrollment, the alpha banner, and
    the enforced limits. Sourced from the `signals-scout` flag payload so the banner and caps can
    change without a deploy to either app."""

    enrolled = serializers.BooleanField(
        help_text=(
            "Whether this project runs scouts. True when the project is in the signals-scout flag's "
            'enrollment set — either listed explicitly in guaranteed_team_ids or covered by the "*" '
            "wildcard (every project that turns scouts on) — and not in skip_team_ids."
        )
    )
    banner_message = serializers.CharField(
        allow_null=True,
        help_text="Free-form announcement banner to show above the scout UI (e.g. alpha run-limit notice), or null when unset.",
    )
    limits = ScoutLimitsSerializer(help_text="The team's enforced scout run caps and current usage.")


# --- Tool catalogue ---------------------------------------------------------


class ScoutToolCatalogueEntrySerializer(serializers.Serializer):
    """One MCP tool, with what a scout would need to call it."""

    name = serializers.CharField(
        source="definition.name",
        help_text="The tool's permanent identifier, for example `insight-get`. This is the name a scout calls.",
    )
    title = serializers.CharField(
        source="definition.title", help_text="The label people read, for example `Get insight`."
    )
    summary = serializers.CharField(
        source="definition.summary",
        help_text=(
            "One line on what the tool does. The tool's full description runs to several kilobytes on some "
            "tools, so it is not part of this listing."
        ),
    )
    category = serializers.CharField(
        source="definition.category",
        help_text="The product area the tool belongs to, for example `Error tracking`. Use it to group the listing.",
    )
    feature = serializers.CharField(
        source="definition.feature",
        help_text="The feature key the MCP server filters on, for example `error_tracking`. Narrower than `category`.",
    )
    required_scopes = serializers.ListField(
        source="definition.required_scopes",
        child=serializers.CharField(),
        help_text="The API scopes a token must carry to call the tool. Empty for a tool that needs none.",
    )
    # Not `read_only`: that name is a DRF `Field` attribute, so a field declared under it
    # shadows the base class and fails the typecheck.
    is_read_only = serializers.BooleanField(
        source="definition.read_only",
        help_text="True when the tool only reads. A false value means the tool can change the project's data.",
    )
    requires_ai_consent = serializers.BooleanField(
        source="definition.requires_ai_consent",
        help_text="True when the tool is hidden until the project consents to AI features.",
    )
    holdable = serializers.BooleanField(
        help_text=(
            "True when a scout run can hold every scope the tool requires. A false value means no scout "
            "reaches the tool, whatever it is granted, so it cannot be configured for one."
        )
    )
    missing_scopes = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Required scopes the baseline `signals_scout` preset does not carry. On a holdable tool these "
            "are what the scout has to be granted, or the preset it has to opt into. On a tool that is not "
            "holdable they include every scope no scout can reach, and can also include scopes a person can "
            "grant. Compare them with `grantable_write_scopes` and `presets` to tell the two apart."
        ),
    )
    feature_flag = serializers.CharField(
        source="definition.feature_flag",
        allow_null=True,
        help_text=(
            "Feature flag key that gates the tool, or null when the tool is always served. The flag resolves "
            "per project, so evaluate it for the project you are configuring before you offer the tool."
        ),
    )
    feature_flag_behavior = serializers.CharField(
        source="definition.feature_flag_behavior",
        allow_null=True,
        help_text=(
            "How `feature_flag` gates the tool: `enable` (served only while the flag is on) or `disable` "
            "(served only while the flag is off). Null means the default, `enable`."
        ),
    )
    feature_flag_variant = serializers.CharField(
        source="definition.feature_flag_variant",
        allow_null=True,
        help_text="Variant of `feature_flag` the tool needs, or null when any truthy value serves it.",
    )
    hidden_when_flag_on = serializers.CharField(
        source="definition.hidden_when_flag_on",
        allow_null=True,
        help_text="A second flag key that hides the tool while it is on, independent of `feature_flag`. Usually null.",
    )
    feature_entitlement = serializers.CharField(
        source="definition.feature_entitlement",
        allow_null=True,
        help_text="Plan feature the organization must have for the tool to be served, or null when the tool is free.",
    )


class ScoutScopePresetSerializer(serializers.Serializer):
    """A scope preset a scout run can be dispatched with."""

    name = serializers.CharField(
        help_text=(
            "The preset's name. `signals_scout` is what every scout holds; `signals_scout_reports` adds the "
            "report channel and is used only by a scout whose skill opted into it."
        )
    )
    scopes = serializers.ListField(
        child=serializers.CharField(),
        help_text="Every scope a token minted from this preset carries, including the internal ones.",
    )


class ScoutToolPresetSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Preset identifier accepted when saving a scout config.")
    label = serializers.CharField(help_text="Human-readable preset name.")  # type: ignore[assignment]
    tools = serializers.ListField(
        child=serializers.CharField(),
        help_text="Exact tool names expanded on save. A preset with non-holdable tools cannot be saved.",
    )


class ScoutToolCatalogueSerializer(serializers.Serializer):
    """The MCP tool catalogue, with the scout scope postures to read it against."""

    tools = ScoutToolCatalogueEntrySerializer(
        many=True,
        help_text=("Every catalogued MCP tool, ordered by name. Tools that a successor has replaced are left out."),
    )
    tool_presets = ScoutToolPresetSerializer(many=True, help_text="Tool selections expanded and validated on save.")
    run_context_tools = serializers.SerializerMethodField(
        help_text="Tools every scout run holds. Show these as always available, excluding them from saved selections."
    )
    presets = ScoutScopePresetSerializer(
        many=True,
        help_text="The scope presets a scout run can be dispatched with, and the scopes each one resolves to.",
    )
    grantable_write_scopes = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "The write scopes a person can grant to one scout from its settings. A scope outside this set "
            "can never be added to a scout's token."
        ),
    )

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_run_context_tools(self, _obj: object) -> list[str]:
        return sorted(SCOUT_RUN_CONTEXT_TOOLS)


# --- Members (reviewer routing) --------------------------------------------


class ScoutMembersQuerySerializer(serializers.Serializer):
    """Query params for `scout-members-list`."""

    search = serializers.CharField(
        required=False,
        help_text=(
            "Case-insensitive substring filter over member email and first/last name. Use it to narrow a "
            "large project's roster to the owner you're trying to match instead of pulling every member."
        ),
    )
    team = serializers.CharField(
        required=False,
        help_text=(
            "Team slug (case-insensitive, no `@org/` prefix), for example `team-desktop`. Narrows the roster "
            "to the members on that team, maintainers first, so a slug from a scout note, CODEOWNERS, or an "
            "owners file resolves to people you can route to. Returns an error, not an empty list, when "
            "the project has no synced team roster or the roster holds no rows for the slug. Rosters sync "
            "team by team, so a slug with no rows usually means that team is not synced here, not that it "
            "does not exist."
        ),
    )


class ScoutMemberTeamSerializer(serializers.Serializer):
    """One team a member belongs to, from the project's synced team roster."""

    provider = serializers.CharField(
        help_text="Where the team is defined, for example `github`. Today every team comes from GitHub."
    )
    slug = serializers.CharField(help_text="The team's slug, lowercased. For example `team-desktop`.")
    name = serializers.CharField(help_text="The team's display name. For example `Team Desktop`.")
    is_maintainer = serializers.BooleanField(
        help_text=(
            "True when this member maintains the team. Prefer maintainers when you pick reviewers for a "
            "team, and treat false as 'not known to maintain it': some rosters sync without roles."
        )
    )


class ScoutMemberActivityObjectSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="The object type in snake case, such as `dashboard` or `feature_flag`.")
    name = serializers.CharField(help_text="The latest name of the object.")


class ScoutMemberActivitySerializer(serializers.Serializer):
    """What one member worked on recently, from their activity summary."""

    headline = serializers.CharField(allow_null=True, help_text="One line about the member's recent work.")
    themes = serializers.ListField(
        child=serializers.CharField(), help_text="The labels of the main threads of the member's recent work."
    )
    owned = ScoutMemberActivityObjectSerializer(
        many=True,
        help_text=f"Up to {MAX_MEMBER_ACTIVITY_OBJECTS} objects the member created or changed, the most edited first.",
    )
    watched = ScoutMemberActivityObjectSerializer(
        many=True,
        help_text=f"Up to {MAX_MEMBER_ACTIVITY_OBJECTS} objects the member opened on several days, the most opened "
        "first. A member who only reads the work shows up here. A specific object here can support a reviewer "
        "pick when the pick's `reason` names it.",
    )
    generated_at = serializers.DateTimeField(allow_null=True, help_text="When the summary was written.")
    stale = serializers.BooleanField(
        help_text="True when the summary waits for a rebuild in a newer format. Give a stale summary less weight."
    )


class ScoutMemberSerializer(serializers.Serializer):
    """One project member's routing identity, for picking a `suggested_reviewers` entry on a report."""

    user_uuid = serializers.CharField(
        help_text=(
            "The member's stable PostHog user UUID — the same id that appears as `created_by.uuid` on "
            "entities they own. A durable handle for this person across runs."
        )
    )
    email = serializers.EmailField(help_text="The member's email — use to match a finding's owner by name/email.")
    first_name = serializers.CharField(help_text="The member's first name (may be empty).")
    last_name = serializers.CharField(help_text="The member's last name (may be empty).")
    github_login = serializers.CharField(
        allow_null=True,
        help_text=(
            "The member's resolved GitHub login (lowercased), already resolved server-side. Null when "
            "the member has no linked GitHub account, which does not stop you routing to them: pass "
            "their `user_uuid` in `suggested_reviewers` and the report reaches them. A null login only "
            "means no draft PR can be opened as that person."
        ),
    )
    teams = ScoutMemberTeamSerializer(
        many=True,
        help_text=(
            "The teams this member is on, from the project's synced team roster. Empty when no roster is "
            "synced, or when the member has no linked GitHub account, since the roster is keyed on that "
            "login. The roster is a periodic snapshot, so it can lag the live team."
        ),
    )
    activity = ScoutMemberActivitySerializer(
        allow_null=True,
        required=False,
        default=None,
        help_text=(
            "What the member worked on recently. Use it as context to check against the report, not as proof: "
            "general activity is not evidence that the member owns the affected work. Filled only when the call "
            f"passes `search` or `team` and returns at most {MAX_MEMBERS_WITH_ACTIVITY} members. Null when the "
            "member has no ready summary, or when activity summaries are not available for this project."
        ),
    )


class ScoutReportDiscussionsQuerySerializer(serializers.Serializer):
    """Query params for `scout-report-discussions-list`."""

    report_id = serializers.UUIDField(
        required=False,
        help_text="Narrow to discussions on one report. Returns nothing for a report your scout never emitted or edited.",
    )
    since = serializers.DateTimeField(
        required=False,
        help_text=(
            "Only discussions started or updated at or after this time, so a discussion that began earlier "
            f"but concluded since is included. Defaults to {DEFAULT_DISCUSSIONS_SINCE.days} days ago. Pass the "
            "`completed_at` of your newest completed run to read only what changed since then."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_DISCUSSIONS_LIMIT,
        default=DEFAULT_DISCUSSIONS_LIMIT,
        help_text=f"Maximum rows to return, newest first. Defaults to {DEFAULT_DISCUSSIONS_LIMIT}.",
    )


class ScoutDiscussionStarterSerializer(serializers.Serializer):
    """The project member who started a discussion."""

    user_uuid = serializers.CharField(
        help_text="The member's stable PostHog user UUID, the same `user_uuid` `scout-members-list` returns."
    )
    first_name = serializers.CharField(help_text="The member's first name (may be empty).")
    last_name = serializers.CharField(help_text="The member's last name (may be empty).")


class ScoutReportDiscussionSerializer(serializers.Serializer):
    """One discussion a person opened on a report your scout emitted or edited."""

    report_id = serializers.CharField(help_text="The report the discussion is about.")
    report_title = serializers.CharField(help_text="The report's title, truncated.")
    involvement = serializers.ChoiceField(
        choices=ReportInvolvement.choices,
        help_text="`authored` when your scout emitted the report, `edited` when it only edited it.",
    )
    source = serializers.ChoiceField(  # type: ignore[assignment]  # field named `source` shadows DRF Field.source
        choices=DiscussionSource.choices,
        help_text="`inbox` when the discussion started from Ask AI in the inbox, `slack` when it started from a reply in the report's Slack thread.",
    )
    task_id = serializers.CharField(help_text="The discussion task.")
    created_at = serializers.DateTimeField(help_text="When the discussion started.")
    active_at = serializers.DateTimeField(
        help_text="When the discussion last changed, for example when a run wrote its summary. Rows sort by it, newest first."
    )
    status = serializers.CharField(
        allow_null=True,
        help_text="Status of the discussion's latest run, for example `in_progress` or `completed`. Null before it runs.",
    )
    task_summary = serializers.CharField(
        allow_null=True,
        help_text=(
            "The latest run's summary of the conversation and its outcome. Null when no run has written one yet, "
            "or when the summary could have been written by someone who may not steer scouts on this project. "
            "For a `slack` discussion, other people in the public thread can shape the summary, so it is "
            "returned when the person who started the discussion may steer scouts."
        ),
    )
    question = serializers.CharField(
        allow_null=True,
        help_text=(
            "For a `slack` discussion, the message that started it, in the person's own words. Null when that "
            "person may not steer scouts on this project, or started a later Slack discussion on the same report. "
            "Always null for an `inbox` discussion, because a scout note carried its question."
        ),
    )
    started_by = ScoutDiscussionStarterSerializer(
        allow_null=True,
        help_text=(
            "The member who opened the discussion: who opened Ask AI on an `inbox` discussion, or whose message "
            "started a `slack` discussion. Not the author of `task_summary`: any project member can rewrite an "
            "`inbox` summary, and others in a Slack thread can shape a `slack` one. Null when the discussion has "
            "no creator, or when the creator no longer has access to this project."
        ),
    )
