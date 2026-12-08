"""DRF viewsets exposing the Signals scout surface over HTTP for MCP consumption.

These wrap the sync Python tools in `scout_harness/tools/` so the headless scout
(and any other agent on the team's PostHog MCP) can call the scout
tools — `runs-list`, `runs-retrieve`, `runs-findings-create`, `memory-list`,
`memory-create`, `memory-delete`, `project-profile-get`, and `members-list` — over
the standard PostHog MCP plumbing.

Auth uses two dedicated scope objects: `signal_scout:read` is user-grantable
via the personal-API-key picker (so a team can introspect runs/scratchpad from
their own clients), while `signal_scout_internal:write` is in
`INTERNAL_API_SCOPE_OBJECTS` and so can't be granted via PAK at all — the
sandbox gets it only via `INTERNAL_SCOPES` when its OAuth token is minted.
This blocks the prompt-injection vector where a user could mint a PAK,
write to the durable scratchpad, and have the scout read it back verbatim
on its next run. Every read filters on `team_id` first; the scout's MCP
token is already pinned to the team.
"""

from __future__ import annotations

import uuid
import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any, cast

from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.utils import timezone
from django.utils.cache import get_conditional_response
from django.utils.dateparse import parse_datetime

import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.clickhouse.query_tagging import tag_queries

# PostHog's `SessionAuthentication` (not DRF's) calls `enforce_two_factor()`.
# Authenticators are tried in order and a browser-session request authenticates on
# the first matching class, so DRF's plain `SessionAuthentication` would let a
# password-only user in a 2FA-enforced org read scout runs/scratchpad without
# completing 2FA.
from posthog.dataclasses import frozen
from posthog.exceptions import InsufficientScope
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.permissions import (
    AccessControlPermission,
    APIScopePermission,
    get_authenticator_scopes,
    scopes_missing_after_legacy_fallback,
)
from posthog.rate_limit import (
    AIBurstRateThrottle,
    AISustainedRateThrottle,
    ClickHouseBurstRateThrottle,
    ClickHouseSustainedRateThrottle,
)
from posthog.temporal.common.client import sync_connect
from posthog.temporal.oauth import SCOUT_DEFAULT_WRITE_SCOPES, SCOUT_GRANTABLE_WRITE_SCOPES
from posthog.user_permissions import UserPermissions

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.signals.backend.activity_summary.search import (
    MAX_MEMBERS_WITH_ACTIVITY,
    MemberActivity,
    member_activities,
)
from products.signals.backend.artefact_schemas import ReviewerState
from products.signals.backend.background_pilot import OPT_OUT_DELETED, capture_background_scout_opted_out
from products.signals.backend.constants import SYSTEM_SCOUT_NAMES
from products.signals.backend.facade.source_scouts import SOURCE_TEMPLATE_METADATA_KEYS
from products.signals.backend.models import (
    DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY,
    SignalProjectProfile,
    SignalReport,
    SignalReportCheck,
    SignalScoutConfig,
    SignalScoutEmission,
    SignalScoutNote,
    SignalScoutRun,
)
from products.signals.backend.pipeline_identity import pipeline_writer_identity
from products.signals.backend.presentation.scout_permissions import ScoutCanonicalTeamAccessPermission
from products.signals.backend.report_access import may_read_reports, may_write_reports
from products.signals.backend.report_charts import ChartSize
from products.signals.backend.report_check_final_agents import MonitoringScoutResult, submit_monitoring_scout_result
from products.signals.backend.report_discussions import list_report_discussions
from products.signals.backend.report_generation.resolve_reviewers import MAX_PROJECT_MEMBERS, list_project_members
from products.signals.backend.report_monitoring_results import InvalidMonitoringResult, MonitoringResultConflict
from products.signals.backend.report_note_mentions import request_mention_author_id
from products.signals.backend.report_scout_notes import leave_report_note
from products.signals.backend.reviewer_rules import ReviewerProposal, ReviewerWriteError
from products.signals.backend.scout_harness.config_registry import enabled_scout_count, ensure_scout_category
from products.signals.backend.scout_harness.create_access import can_create_scout
from products.signals.backend.scout_harness.deprecation import deprecation_metadata_of
from products.signals.backend.scout_harness.fleet_sync import materialize_scout_fleet
from products.signals.backend.scout_harness.lazy_seed import (
    SCOUT_ROLE_OPERATIONAL,
    SCOUT_ROLE_SPECIALIST,
    SCOUT_SKILL_CATEGORY,
    is_operational_scout,
    scout_skill_origin,
)
from products.signals.backend.scout_harness.lifecycle_lock import (
    lock_protected_changes,
    record_lifecycle_refusal,
    resolve_auth_kind,
    user_holds_scout_lifecycle_claim,
)
from products.signals.backend.scout_harness.message_routes import scout_send_message_enabled
from products.signals.backend.scout_harness.precheck import (
    dry_run_scout_precheck,
    resolve_effective_precheck,
    scout_skill_is_canonical,
)
from products.signals.backend.scout_harness.run_gates import (
    ScoutRunRejection,
    ScoutRunRejectionKind,
    check_fleet_gates,
    check_run_in_flight,
    check_scout_spend_limit,
    check_spend_gates,
    live_lane_runs,
    scout_lane_runs,
)
from products.signals.backend.scout_harness.scout_naming import SLUG_ALLOCATION_ATTEMPTS, allocate_scout_slug
from products.signals.backend.scout_harness.serializers import (
    REPOSITORIES_REACHABILITY_CHECKED_CONTEXT_KEY,
    CancelReportCheckRequestSerializer,
    CreateReportCheckRequestSerializer,
    EditReportRequestSerializer,
    EditReportResponseSerializer,
    EmitFindingRequestSerializer,
    EmitFindingResponseSerializer,
    EmitReportResponseSerializer,
    EvidenceEntrySerializer,
    FleetFindingsSummaryQuerySerializer,
    FleetFindingsSummarySerializer,
    ForgetRequestSerializer,
    ForgetResponseSerializer,
    LighthouseAuditRequestSerializer,
    LighthouseAuditResponseSerializer,
    ListReportChecksQuerySerializer,
    ProjectProfileQuerySerializer,
    ProjectProfileSerializer,
    RecentEmissionsQuerySerializer,
    RecentRunsPerScoutQuerySerializer,
    RecordCheckResultRequestSerializer,
    RecordCheckResultResponseSerializer,
    RecordStructuredOutputRequestSerializer,
    RecordStructuredOutputResponseSerializer,
    RememberConflictSerializer,
    RememberRequestSerializer,
    ScoutCheckSummarySerializer,
    ScoutEmissionReportLinkSerializer,
    ScoutEmitReportRequestSerializer,
    ScoutFleetSyncQuerySerializer,
    ScoutMemberSerializer,
    ScoutMembersQuerySerializer,
    ScoutMessageSerializer,
    ScoutMessagesQuerySerializer,
    ScoutMetadataSerializer,
    ScoutNoteCreateRequestSerializer,
    ScoutNoteSerializer,
    ScoutNotesQuerySerializer,
    ScoutOrigin,
    ScoutPublishHandoverQuerySerializer,
    ScoutPublishHandoverSerializer,
    ScoutReportDiscussionSerializer,
    ScoutReportDiscussionsQuerySerializer,
    ScoutRunIdsBatchRequestSerializer,
    ScoutToolCatalogueSerializer,
    ScratchpadEntrySerializer,
    SearchMemoryQuerySerializer,
    SearchRecentRunsQuerySerializer,
    SendScoutMessageRequestSerializer,
    SendScoutMessageResponseSerializer,
    SignalScoutConfigCreateSerializer,
    SignalScoutConfigListQuerySerializer,
    SignalScoutConfigSerializer,
    SignalScoutConfigUpdateSerializer,
    SignalScoutCreateResponseSerializer,
    SignalScoutCreateSerializer,
    SignalScoutEmissionSerializer,
    SignalScoutManualRunRequestSerializer,
    SignalScoutManualRunSerializer,
    SignalScoutPrecheckTestRequestSerializer,
    SignalScoutPrecheckTestSerializer,
    SignalScoutRunDetailSerializer,
    SignalScoutRunSummarySerializer,
    SubmitMonitoringResultRequestSerializer,
    SubmitMonitoringResultResponseSerializer,
    validate_scout_repositories,
)
from products.signals.backend.scout_harness.skill_loader import (
    REPORT_CHANNEL_TOOLS,
    SkillNotFoundError,
    load_skill_for_run,
    resolve_scout_acting_user_id,
)
from products.signals.backend.scout_harness.suggestions import mark_suggestion_created
from products.signals.backend.scout_harness.team_limits import (
    max_enabled_scouts_for_team,
    resolve_team_metadata,
    withheld_skills_for_team,
)
from products.signals.backend.scout_harness.tool_catalogue import get_scout_tool_catalogue, scout_tool_access_enabled
from products.signals.backend.scout_harness.tools.checks import (
    InvalidCheckResultError,
    InvalidCheckWriteError,
    cancel_report_check,
    create_report_check,
    list_report_checks,
    record_check_result,
)
from products.signals.backend.scout_harness.tools.emit import (
    EvidenceEntry,
    InvalidEmitError,
    emit_eligibility_for_run,
    emit_finding_sync,
)
from products.signals.backend.scout_harness.tools.lighthouse import (
    MAX_AUDITS_PER_RUN,
    RUN_AUDIT_COUNT_KEY,
    InvalidLighthouseTargetError,
    LighthouseAuditFailedError,
    LighthouseFleetBusyError,
    LighthouseUnavailableError,
    audits_remaining_for_run,
    execute_lighthouse_audit,
    prepare_lighthouse_audit,
)
from products.signals.backend.scout_harness.tools.messages import (
    DEFAULT_MESSAGES_LIST_LIMIT,
    MAX_MESSAGES_LIST_LIMIT,
    InvalidMessageError,
    list_messages,
    send_message_sync,
)
from products.signals.backend.scout_harness.tools.notes import (
    DEFAULT_NOTES_LIST_LIMIT,
    InvalidNoteError,
    delete_note,
    leave_note,
    list_notes,
)
from products.signals.backend.scout_harness.tools.profile import get_project_profile
from products.signals.backend.scout_harness.tools.report import (
    EmitReportResult,
    ReportChartInput,
    ReportEvidence,
    ReportLinkInput,
    ReportMetricComparisonInput,
    ReportMetricInput,
    ReviewerInput,
    edit_report_sync,
    emit_report_sync,
)
from products.signals.backend.scout_harness.tools.report_author import ReportAuthor, ScoutRunReportAuthor
from products.signals.backend.scout_harness.tools.runs import (
    DEFAULT_FINDINGS_WINDOW_HOURS,
    DEFAULT_RUNS_PER_SCOUT,
    DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS,
    fleet_findings_summary,
    get_run,
    recent_run_ids_per_scout,
    run_id_for_sandbox_task,
    runs_by_id,
    runs_version,
    search_recent_runs,
)
from products.signals.backend.scout_harness.tools.scratchpad import (
    NOT_IN_USE_KEY_PREFIX,
    InvalidScratchpadError,
    ScratchpadConflictError,
    ScratchpadForgetRefusedError,
    assert_skill_may_forget,
    discard,
    forget,
    record_not_in_use_write,
    remember,
    search_scratchpad,
)
from products.signals.backend.scout_harness.tools.structured_output import (
    InvalidStructuredOutputError,
    StructuredOutputDeliveryError,
    StructuredOutputRecord,
    record_structured_output_sync,
)
from products.signals.backend.scout_harness.trial_access import (
    saved_reads_for_request,
    trial_run_for_request,
    trial_state_errors,
    trial_store_for_request,
)
from products.signals.backend.scout_harness.trial_views import ScoutTrialConfigMixin
from products.signals.backend.scout_report import InvalidScoutReportError
from products.signals.backend.scout_report_actions import stored_report_actions
from products.signals.backend.task_attribution import resolve_request_attribution
from products.signals.backend.tasks import enqueue_project_profile_build
from products.signals.backend.trial.service import TrialService
from products.skills.backend.api.skill_services import (
    LLMSkillDuplicateNameConflictError,
    create_skill,
    resolve_skill_owners_for_names,
)
from products.skills.backend.models.skills import LLMSkill, LLMSkillFile
from products.tasks.backend.facade import api as tasks_facade

logger = structlog.get_logger(__name__)

# Hard cap on the per-run emissions response. Far above any realistic run (a scout emits a
# handful of findings), so it never truncates in practice — it just bounds a pathological
# retry-heavy run rather than leaving the payload unbounded.
MAX_EMISSIONS_PER_RUN = 1000

# Upper bound on rows returned by the batched emissions endpoints. A scout emits a handful of findings
# per run, so even the 120-run findings window stays in the low hundreds; this only bounds a pathological
# payload, mirroring `MAX_EMISSIONS_PER_RUN` for the single-run path.
MAX_EMISSIONS_PER_BATCH = 5000

# Page size for the cross-run `recent-emissions` action: the default when the caller omits `limit`,
# and the hard ceiling it's clamped to. Bounded so an agent asking "what has the fleet surfaced
# lately?" gets a useful window in one call without an unbounded scan; walk back via `date_to`.
DEFAULT_RECENT_EMISSIONS_LIMIT = 50
MAX_RECENT_EMISSIONS_LIMIT = 200


class _StructuredOutputDeliveryFailed(exceptions.APIException):
    """503 for a failed structured-output event forward: transient and safe to retry
    (deterministic event ids), unlike a 400 the agent would read as "fix the batch"."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "structured_output_delivery_failed"


class _LighthouseNotConfigured(exceptions.APIException):
    """501 for a deployment with no Browserless provisioned: the capability is absent here,
    which is a different thing from the request being wrong, and no retry will fix it."""

    status_code = status.HTTP_501_NOT_IMPLEMENTED
    default_code = "lighthouse_not_configured"


class _LighthouseFleetBusy(exceptions.APIException):
    """503 for an audit the fleet's egress budget refused. Nothing is wrong with the request and
    the budget refills on its own, so this reads as "come back", not as a failed audit."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "lighthouse_fleet_busy"


# `SignalScoutRunViewSet.lookup_field` is `run_id`, but the model's PK field is `id`, so
# drf-spectacular can't derive the path-param type from the model and warns (fatal under
# `--fail-on-warn`). Declare the param explicitly on every detail action instead.
_RUN_ID_PATH_PARAMETER = OpenApiParameter(
    name="run_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="UUID of the `SignalScoutRun` bridge row.",
)


def _caller_carries_scout_internal_scope(request: Request) -> bool:
    """True only when the request authenticates with the sandbox-internal scout scope.

    The profile build — whether a `force_refresh` rebuild or the lazy build on cache miss —
    runs per-section table scans plus the ClickHouse top-events aggregation and writes a
    row. Honoring either for any `signal_scout:read` PAK would let an attacker spam
    expensive recomputes, and honoring either on a session-authenticated GET makes the
    rebuild CSRF-triggerable (DRF exempts safe methods from CSRF). The headless scout's
    sandbox OAuth token is the only caller that legitimately builds inline, and it's minted
    with `signal_scout_internal:write` via `SCOUT_INTERNAL_SCOPES` — so gate the build on
    that scope. Session and other non-token auth carry no API scopes and never pass, which
    closes the CSRF path; untrusted read callers get the cached profile or a 404. `*`
    (full-access consent) deliberately does not match: internal scopes are not reachable
    via user-consented tokens.
    """
    authenticator = request.successful_authenticator
    if isinstance(authenticator, PersonalAPIKeyAuthentication):
        scopes = authenticator.personal_api_key.scopes or []
    elif isinstance(authenticator, OAuthAccessTokenAuthentication):
        scopes = (authenticator.access_token.scope or "").split()
    else:
        return False
    return "signal_scout_internal:write" in scopes


def _sandbox_bound_task_id(request: Request) -> uuid.UUID | None:
    """The task an OAuth sandbox token is bound to, or None for every other caller."""
    authenticator = request.successful_authenticator
    if not isinstance(authenticator, OAuthAccessTokenAuthentication):
        return None
    return authenticator.access_token.sandbox_task_id


def _may_read_reports(request: Request, view: APIView, canonical_team: Team) -> bool:
    """Whether this caller could read the inbox reports a `report_dismissal` note quotes.

    Those notes carry a report's id, title, and the reviewer's dismissal text, all of which the
    reports API gates on the `inbox` scope object. The notes surface rides `signal_scout` instead,
    so both of that API's legs are re-checked here or a caller reads report content it cannot
    reach canonically. Mirrors the `signal_scout:read` + `inbox:read` pair on `emission_reports`.

    Both legs matter independently. A token carries API scopes, and one without inbox read is
    refused. Every caller, token or session, must also clear the `task` RBAC bar on the canonical
    team, because an admin can grant a member scout access while withholding task access, and a
    session caller carries no scopes for the first leg to inspect.

    Scopes come from `get_authenticator_scopes` rather than a local isinstance ladder: this
    viewset also admits ID-JAG tokens, and a ladder that misses an authenticator returns no
    scopes, which reads as "session caller" and skips the first leg entirely.
    """
    scopes = get_authenticator_scopes(request.successful_authenticator)
    if scopes is not None and "*" not in scopes:
        if scopes_missing_after_legacy_fallback(request, view, scopes, ["inbox:read"]):
            return False

    user = request.user
    if not isinstance(user, User):
        return False
    return may_read_reports(user=user, team=canonical_team)


def _may_write_reports(request: Request, view: APIView, canonical_team: Team) -> bool:
    """Whether this caller could append to an inbox report's activity log canonically.

    A note left from a report appends a `scout_note_left` artefact, and the reports artefact API
    gates every write on the `inbox:write` + `task:write` pair plus the `task` editor bar. The
    notes surface rides `signal_scout`, so both legs are re-checked here, as `_may_read_reports`
    does on the read side, or steering access alone would write to a report the caller may not edit.
    """
    scopes = get_authenticator_scopes(request.successful_authenticator)
    if scopes is not None and "*" not in scopes:
        if scopes_missing_after_legacy_fallback(request, view, scopes, ["inbox:write", "task:write"]):
            return False

    user = request.user
    if not isinstance(user, User):
        return False
    return may_write_reports(user=user, team=canonical_team)


class Conflict(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A run for this scout is already in progress."
    default_code = "conflict"


def _remember_conflict_response(conflict: ScratchpadConflictError) -> Response:
    return Response(
        RememberConflictSerializer({"detail": str(conflict), "updated_at": conflict.current_updated_at}).data,
        status=status.HTTP_409_CONFLICT,
    )


class StopUnavailable(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Could not reach the run's workflow. Try again."
    default_code = "stop_unavailable"


def _raise_rejection(rejection: ScoutRunRejection) -> None:
    """Surface a shared pre-dispatch gate rejection as this endpoint's DRF exception."""
    if rejection.kind is ScoutRunRejectionKind.FORBIDDEN:
        raise exceptions.PermissionDenied(detail=rejection.detail)
    if rejection.kind is ScoutRunRejectionKind.CONFLICT:
        raise Conflict(detail=rejection.detail)
    # A client reads the gate's reason from `code` to tell a spent limit from DRF's generic `throttled`.
    raise exceptions.Throttled(detail=rejection.detail, code=rejection.reason)


def _reject_if_manual_run_suppressed(team_id: int) -> None:
    """Apply the fleet-level gates the scheduled coordinator enforces, so a manual trigger can't
    run a scout the scheduled path would deliberately suppress: the enrollment kill switch (403)
    and the per-team daily run budget (429). The checks themselves live in `run_gates` because the
    workflow-triggered path has to apply exactly the same ones; this only maps the outcome onto
    DRF. `team_id` is the canonical (parent) project id, matching how the coordinator plans.
    """
    rejection = check_fleet_gates(team_id)
    if rejection is not None:
        _raise_rejection(rejection)


def _manual_run_note(raw: object) -> str:
    """The one-off steering note on a `run` request, normalized to bare text.

    Whitespace-only is nothing at all, so a note of blanks neither escalates the required scopes
    nor reaches the run: both the scope hook (reading the raw body) and the action (reading the
    validated body) resolve a note through here, so they can never disagree on whether one is set.
    """
    return raw.strip() if isinstance(raw, str) else ""


def _parse_run_id_or_404(kwargs: dict) -> uuid.UUID:
    """Parse the run-id URL kwarg as a UUID; raise 404 on missing or malformed.

    Accepts either `run_id` (the canonical name across the scout surface, set via
    `SignalScoutRunViewSet.lookup_field`) or `id` (the legacy/config-viewset name) so
    the same helper backs both. DRF routes any string the default `lookup_value_regex`
    accepts (anything except `/` and `.`) into the action, so the action is responsible
    for rejecting non-UUID inputs cleanly rather than letting them surface as 500s from
    `UUIDField.to_python()` on the underlying ORM query.
    """
    raw = kwargs.get("run_id") or kwargs.get("id")
    if raw is None:
        raise exceptions.NotFound()
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        raise exceptions.NotFound()


def _canonical_team_id(view: TeamAndOrgViewSetMixin) -> int:
    """Canonical (parent/project) team id for scout queries.

    `view.team_id` is the raw URL team and may be a child environment, but scout
    models are `TeamScopedRootMixin` and persist under the canonical parent team
    (`RootTeamMixin.save` rewrites child writes). `TeamAndOrgViewSetMixin` already
    scopes the manager to this canonical id; passing the raw child id to the harness
    helpers adds a contradictory `team_id` predicate, so list/retrieve return
    empty/404 for legitimate rows in child-environment requests. `self.team` is a
    cached_property loaded by the permission checks, so reading `parent_team_id` is
    free. Mirrors the canonicalization in `TeamAndOrgViewSetMixin.initial`.
    """
    return view.team.parent_team_id or view.team_id


def _to_report_charts(entries: list[dict] | None) -> list[ReportChartInput] | None:
    """Map validated `charts` entries to `ReportChartInput`s for the report tools. Content validation
    lives in `ReportChart`, which the tools build from these; this only crosses the DRF boundary so a
    malformed chart still surfaces as an invalid-report error.

    An absent or null `charts` yields None, which an edit reads as "leave the report's charts alone".
    An empty list is preserved as an empty list, because on an edit that is the instruction to take
    the report's charts down (see `_build_edit_charts`). Emit treats both the same way."""
    if entries is None:
        return None
    return [
        ReportChartInput(
            chart_id=entry["chart_id"],
            title=entry["title"],
            query=entry["query"],
            caption=entry.get("caption") or None,
            # Narrowed by the serializer's choices; the cast only crosses the untyped DRF dict.
            size=cast("ChartSize | None", entry.get("size") or None),
        )
        for entry in entries
    ]


def _to_report_metrics(entries: list[dict] | None) -> list[ReportMetricInput] | None:
    if entries is None:
        return None
    return [
        ReportMetricInput(
            metric_id=entry["metric_id"],
            title=entry["title"],
            kind=entry["kind"],
            query=entry["query"],
            role=entry["role"],
            value=entry.get("value"),
            value_at=entry["value_at"].isoformat() if entry.get("value_at") is not None else None,
            series=entry.get("series"),
            value_format=entry["value_format"],
            unit=entry.get("unit"),
            caption=entry.get("caption"),
            comparison=(
                ReportMetricComparisonInput(
                    value=entry["comparison"]["value"],
                    label=entry["comparison"]["label"],
                )
                if entry.get("comparison") is not None
                else None
            ),
        )
        for entry in entries
    ]


def _to_report_evidence(entries: list[dict] | None) -> list[ReportEvidence] | None:
    """Map validated evidence entries to `ReportEvidence`s for the report tools. Empty/None yields
    None, which the edit path reads as "no evidence supplied"."""
    if not entries:
        return None
    return [ReportEvidence(description=entry["description"], source_id=entry["source_id"]) for entry in entries]


def _to_report_links(entries: list[dict] | None) -> list[ReportLinkInput] | None:
    """Map validated `links` entries to `ReportLinkInput`s for the report tools, so the tool layer
    has no DRF dependency. Empty/None yields None, which the tool reads as "no links supplied"."""
    if not entries:
        return None
    return [
        ReportLinkInput(
            kind=entry["kind"],
            report_id=entry["report_id"],
            reason=entry.get("reason") or None,
        )
        for entry in entries
    ]


def _to_source_issue_urls(entries: list[dict] | None) -> list[str] | None:
    """Map validated `source_issues` entries to the issue URLs the report tools take."""
    if not entries:
        return None
    return [entry["url"] for entry in entries]


def _to_reviewer_inputs(entries: list[dict] | None) -> list[ReviewerInput] | None:
    """Convert serializer UUIDs to tool inputs, keeping an empty selection distinct from an omitted field."""
    if entries is None:
        return None
    return [
        ReviewerInput(
            github_login=entry.get("github_login"),
            user_uuid=str(entry["user_uuid"]) if entry.get("user_uuid") else None,
            reason=entry.get("reason") or None,
        )
        for entry in entries
    ]


def emit_report_from_validated_data(*, team: Team, author: ReportAuthor, data: dict) -> EmitReportResult:
    """Author a report from a validated `EmitReportRequestSerializer` body. Shared by the scout
    `emit-report` action and the inbox `create` action, so both authors take one path. Only the scout body
    carries `brief`, so a report a person files has none."""
    try:
        return emit_report_sync(
            team=team,
            author=author,
            title=data["title"],
            summary=data["summary"],
            brief=data.get("brief"),
            evidence=_to_report_evidence(data["evidence"]) or [],
            actionability_explanation=data["actionability_explanation"],
            actionability=data["actionability"],
            already_addressed=data.get("already_addressed", False),
            repository=data.get("repository"),
            priority=data.get("priority"),
            priority_explanation=data.get("priority_explanation"),
            suggested_reviewers=_to_reviewer_inputs(data.get("suggested_reviewers")),
            charts=_to_report_charts(data.get("charts")),
            metrics=_to_report_metrics(data.get("metrics")),
            suggested_prompts=data.get("suggested_prompts"),
            links=_to_report_links(data.get("links")),
            idempotency_key=data.get("idempotency_key"),
            tags=data.get("tags"),
            source_issues=_to_source_issue_urls(data.get("source_issues")),
        )
    except InvalidScoutReportError as exc:
        raise exceptions.ValidationError({"detail": str(exc)})


def emit_report_response_data(result: EmitReportResult) -> dict[str, Any]:
    return EmitReportResponseSerializer(
        {
            "report_id": result.report_id,
            "report_status": result.status,
            "emitted": result.emitted,
            "skipped_reason": result.skipped_reason,
            "safety_explanation": result.safety_explanation,
            "remediation": result.remediation,
            "idempotent_replay": result.idempotent_replay,
            "quality_hints": [dataclasses.asdict(hint) for hint in result.quality_hints],
        }
    ).data


def _resolve_emission_report_links(
    team_id: int, canonical_team: Team, emissions: list[SignalScoutEmission], *, log_context: dict
) -> list[dict]:
    """Map each emitted finding to the inbox report (if any) its signal grouped into.

    One ClickHouse round-trip for the whole set: resolve every finding's `source_id` to the
    `report_id` its signal grouped into (best effort — unmatched/deleted findings drop out). Query
    with the canonical team so the injected `document_embeddings.team_id` guard matches where signals
    persist (child-environment requests would otherwise find none). CH/HogQL failures degrade to "no
    links" rather than 500-ing the whole page.

    Hydrate the resolved report ids into minimal projections. Exclude DELETED and SUPPRESSED reports —
    ClickHouse soft-delete and Postgres status can drift, and `SignalReportViewSet` hides both from its
    default retrieve/list flow, so a chip linking to either would deep-link to a page that can't load
    it. Treat that as "no link" rather than a dangling chip.

    Shared by the per-run and batched report endpoints so the link shape stays identical.
    """
    source_ids = [e.source_id for e in emissions if e.source_id]
    source_id_to_report_id: dict[str, str] = {}
    if source_ids:
        try:
            # Deferred: keeps the heavy Signals Temporal workflow/activity graph (dragged in by the
            # `products.signals.backend.temporal` package aggregator) off the route-load path — this
            # viewset is imported by routes.py just to register routes.
            from products.signals.backend.temporal.signal_queries import (
                fetch_report_ids_for_source_ids,  # noqa: PLC0415
            )

            source_id_to_report_id = fetch_report_ids_for_source_ids(canonical_team, source_ids)
        except Exception:
            logger.exception("scout_emission_reports_lookup_failed", team_id=team_id, **log_context)

    report_ids = {rid for rid in source_id_to_report_id.values() if rid}
    reports_by_id = {
        str(row["id"]): row
        for row in SignalReport.objects.filter(team_id=team_id, id__in=report_ids)
        .exclude(status__in=[SignalReport.Status.DELETED, SignalReport.Status.SUPPRESSED])
        .values("id", "title", "status")
    }

    links = []
    for emission in emissions:
        report_id = source_id_to_report_id.get(emission.source_id)
        links.append(
            {
                "finding_id": emission.finding_id,
                "source_id": emission.source_id,
                "report": reports_by_id.get(report_id) if report_id else None,
            }
        )
    return links


class SignalScoutRunViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Run history + finding emission for the headless agent."""

    serializer_class = SignalScoutRunSummarySerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # `.unscoped()` bypasses the fail-closed TeamScopedManager; this class-attribute queryset
    # evaluates at module-load time (before any request → no team context). All read paths
    # in this viewset filter by `team_id` explicitly via the harness helpers, so leaving
    # this unscoped is safe. Same shape `customer_analytics.AccountViewSet` uses.
    queryset = SignalScoutRun.objects.unscoped()
    # Lookup is the run's UUID PK, surfaced as `run_id` to match how the rest of the scout
    # surface (serializers, scratchpad lineage, emission `source_id`) names it — the legacy
    # `id` path param read inconsistently against `run_id` everywhere else. `_parse_run_id_or_404`
    # still accepts both. No `lookup_value_regex` — use DRF's default and let the view actions
    # parse the raw segment with `uuid.UUID()` so malformed IDs return a clean 404 rather than
    # hitting `.filter(id=…)` with a non-UUID and blowing up on Django's UUIDField conversion.
    lookup_field = "run_id"
    # `list` returns a raw newest-first array (capped at limit=100 by the query serializer),
    # not a paginated wrapper. Generated TS clients infer pagination from the global default
    # otherwise, and the runtime shape diverges from the OpenAPI schema. Per-action overrides
    # on POSTs (emit-signal, forget) already disable pagination at the @action level.
    pagination_class = None

    def get_serializer_context(self) -> dict[str, object]:
        context = super().get_serializer_context()
        context["may_read_reports"] = _may_read_reports(self.request, self, self.team.parent_team or self.team)
        return context

    def initial(self, request: Request, *args: object, **kwargs: object) -> None:
        super().initial(request, *args, **kwargs)
        team_id = _canonical_team_id(self)
        private = trial_store_for_request(request, team_id)
        identifier = kwargs.get("run_id")
        target = None
        if identifier is not None:
            run_id = _parse_run_id_or_404({"run_id": identifier})
            target = (
                SignalScoutRun.objects.for_team(team_id)
                .filter(id=run_id, metadata__scout_trial__version=1)
                .select_related("task_run__task")
                .first()
            )
        if target is not None:
            tag_queries(is_scout_experiment=True)
            bound = _sandbox_bound_task_id(request)
            if (bound is not None and bound != target.task_run.task_id) or (
                bound is None and target.task_run.task.created_by_id != request.user.pk
            ):
                raise exceptions.NotFound()
        if private is not None and request.method not in {"GET", "HEAD", "OPTIONS"}:
            if identifier is not None and str(identifier) != str(private.run.id):
                raise exceptions.NotFound()
            if self.action not in {
                "emit_report",
                "edit_report",
                "emissions_batch",
                "emission_reports_batch",
            }:
                with trial_state_errors():
                    private.invalidate("The scout requested a write that private trials do not support.")
                raise exceptions.ValidationError("This action is unavailable for this run.")

    def get_throttles(self):
        if self.action == "lighthouse_audit":
            # A browser load under throttling, tens of seconds of a Browserless session. The
            # per-run cap bounds one scout; this bounds the fleet if several start auditing at once.
            return [AIBurstRateThrottle(), AISustainedRateThrottle()]
        return super().get_throttles()

    @validated_request(
        query_serializer=SearchRecentRunsQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutRunSummarySerializer(many=True),
                description="Recent run summaries newest-first.",
            ),
        },
        summary="Search recent agent runs",
        description=(
            "Return the most recent `SignalScoutRun` summaries for this project, newest first. "
            "Used by the headless scout to dedupe against work other runs already covered. ILIKE "
            "matches on `summary`. `date_from` / `date_to` are a half-open window on `created_at` "
            "(`>= date_from`, `< date_to`); pass `date_to` and `before_id` (the oldest run's "
            "`created_at` and `run_id`) on subsequent calls to walk past the 100-row cap. Pass "
            "`emitted=true` to see only runs that surfaced a finding or authored or edited a report, "
            "`touched_report=true` for only runs that authored or edited a report, and `status` for "
            "one run state. Pass `skill_name` (optionally with `skill_version`) to scope to a single "
            "scout, or `exclude_skill_name` to leave one scout's runs out before `limit` applies. "
            "Results capped at 100."
        ),
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        date_from = validated.get("date_from")
        date_to = validated.get("date_to")
        before_id = validated.get("before_id")
        text = validated.get("text") or None
        emitted = validated.get("emitted")
        touched_report = validated.get("touched_report")
        status = validated.get("status") or None
        skill_name = validated.get("skill_name") or None
        skill_version = validated.get("skill_version")
        exclude_skill_name = validated.get("exclude_skill_name") or None
        limit = validated.get("limit") or 20
        saved = saved_reads_for_request(request, _canonical_team_id(self))
        rows = search_recent_runs(
            team_id=_canonical_team_id(self),
            date_from=date_from,
            date_to=date_to,
            before_id=before_id,
            text=text,
            emitted=emitted,
            touched_report=touched_report,
            status=status,
            skill_name=skill_name,
            skill_version=skill_version,
            limit=limit,
            exclude_skill_names=[
                name for name in (exclude_skill_name, saved.context.skill_name if saved else None) if name
            ],
        )
        if saved is not None:
            rows = saved.recent_runs(
                rows,
                date_from=date_from,
                date_to=date_to,
                before_id=before_id,
                text=text,
                emitted=emitted,
                touched_report=touched_report,
                status=status,
                skill_name=skill_name,
                skill_version=skill_version,
                limit=limit,
                exclude_skill_name=exclude_skill_name,
            )
        return Response(
            SignalScoutRunSummarySerializer(
                [row.as_dict() for row in rows], many=True, context=self.get_serializer_context()
            ).data
        )

    @validated_request(
        query_serializer=RecentRunsPerScoutQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutRunSummarySerializer(many=True),
                description="Each scout's most recent runs, newest-first across the fleet.",
            ),
            304: OpenApiResponse(
                description="The runs match the `ETag` sent in `If-None-Match`, so the body is left out.",
            ),
            412: OpenApiResponse(description="The runs do not match the `ETag` sent in `If-Match`."),
        },
        summary="List each scout's most recent runs",
        description=(
            "Return the most recent `per_scout_limit` runs of *every* configured scout on the "
            "project (default 100), newest-first across the fleet. The per-scout probe is the point: "
            "a fleet-wide time window has to serve hourly and weekly scouts from one result cap, so "
            "the busy scouts crowd out the sparse ones and a scout's visible history shrinks as the "
            "rest of the fleet gets busier. Probing each `skill_name` gives every scout the same "
            "depth of history whatever its schedule, and bounds the response at scouts x "
            "`per_scout_limit` rather than at the fleet's run rate. Only scouts that still have a "
            "config are covered, so runs left behind by a deleted or renamed scout are excluded. "
            "Runs older than the staleness guard are excluded too, so a scout that stopped running "
            "reads as stale instead of healthy — `max_age_days` (default 30) is that guard's floor, "
            "which each scout's own cadence extends. Use `list` instead when you want a literal "
            "time window or a text/emitted filter. Pass `skill_name` to probe one scout only. "
            "Strictly team-scoped."
        ),
        operation_id="signals_scout_runs_recent_per_scout",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=False,
        methods=["get"],
        url_path="recent-per-scout",
        required_scopes=["signal_scout:read"],
        pagination_class=None,
    )
    def recent_per_scout(self, request: Request, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        serializer_context = self.get_serializer_context()
        saved = saved_reads_for_request(request, _canonical_team_id(self))
        per_scout_limit = validated.get("per_scout_limit") or DEFAULT_RUNS_PER_SCOUT
        max_age_days = validated.get("max_age_days") or DEFAULT_RUNS_PER_SCOUT_MAX_AGE_DAYS
        skill_name = validated.get("skill_name")
        run_ids = recent_run_ids_per_scout(
            team_id=_canonical_team_id(self),
            per_scout_limit=per_scout_limit,
            max_age_days=max_age_days,
            exclude_skill_name=saved.context.skill_name if saved is not None else None,
            skill_name=skill_name,
        )
        if saved is not None:
            rows = runs_by_id(team_id=_canonical_team_id(self), run_ids=run_ids)
            rows.extend(
                saved.recent_runs(
                    [],
                    limit=per_scout_limit,
                    date_from=timezone.now() - timedelta(days=max_age_days),
                    skill_name=skill_name,
                )
            )
            rows.sort(key=lambda row: row.created_at, reverse=True)
            return Response(
                SignalScoutRunSummarySerializer(
                    [row.as_dict() for row in rows], many=True, context=serializer_context
                ).data
            )
        # The inbox polls this every minute. A browser revalidates a `no-cache` body with
        # If-None-Match by itself, so an unchanged fleet costs the narrow version read, not hydration.
        report_access = int(bool(serializer_context["may_read_reports"]))
        etag = f'"{report_access}:{runs_version(team_id=_canonical_team_id(self), run_ids=run_ids)}"'
        conditional = get_conditional_response(request._request, etag=etag)
        if conditional is not None:
            # 304 for a matching If-None-Match, 412 for a failed If-Match.
            response = Response(status=conditional.status_code)
        else:
            rows = runs_by_id(team_id=_canonical_team_id(self), run_ids=run_ids)
            response = Response(
                SignalScoutRunSummarySerializer(
                    [row.as_dict() for row in rows], many=True, context=serializer_context
                ).data
            )
        response["ETag"] = etag
        response["Cache-Control"] = "private, no-cache"
        return response

    @validated_request(
        query_serializer=FleetFindingsSummaryQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=FleetFindingsSummarySerializer,
                description="Fleet-wide tally of recent scout output — findings and report activity.",
            ),
        },
        summary="Summarise recent scout output across the fleet",
        description=(
            "Return a cheap fleet-wide tally of the output the scout troop produced in the recent window — "
            "the finding count, the distinct reports authored/edited via the report channel, the number of "
            "distinct scouts behind them, and the latest output time. Backs the 'Scout findings' callout so "
            "it renders from one query instead of the client paging through the whole runs window. Counts "
            "runs that emitted at least one finding (`emitted_count > 0`) or authored/edited an inbox report "
            "within the last `window_hours` (default 72), capped to the most recent 120 such runs so the "
            "count matches what the findings list renders. Strictly team-scoped."
        ),
        operation_id="signals_scout_runs_findings_summary",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="findings/summary",
        required_scopes=["signal_scout:read"],
        pagination_class=None,
    )
    def findings_summary(self, request: Request, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        window_hours = validated.get("window_hours") or DEFAULT_FINDINGS_WINDOW_HOURS
        summary = fleet_findings_summary(team_id=_canonical_team_id(self), window_hours=window_hours)
        return Response(FleetFindingsSummarySerializer(summary.as_dict()).data)

    @extend_schema(
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(response=SignalScoutRunDetailSerializer, description="Full run detail."),
            404: OpenApiResponse(description="Run not found or not visible to this project."),
        },
        summary="Get a run by ID",
        description=(
            "Return the full `SignalScoutRun` row. Status, timing, and error flow from the linked "
            "`tasks.TaskRun`. Strictly team-scoped — a UUID belonging to another team returns 404."
        ),
    )
    def retrieve(self, request: Request, *args, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)
        saved = saved_reads_for_request(request, _canonical_team_id(self))
        if saved is not None:
            for row in saved.context.recent_runs:
                if row.get("run_id") == str(run_id):
                    return Response(SignalScoutRunDetailSerializer(row, context=self.get_serializer_context()).data)
        detail = get_run(team_id=_canonical_team_id(self), run_id=str(run_id))
        if detail is None:
            raise exceptions.NotFound()
        body = detail.as_dict()
        private = trial_store_for_request(request, _canonical_team_id(self))
        if private is not None and private.run.id == run_id:
            reports = private.reports()
            body["emitted_report_ids"] = [report.id for report in reports if report.source_report_id is None]
            body["edited_report_ids"] = [report.id for report in reports if report.source_report_id is not None]
        return Response(SignalScoutRunDetailSerializer(body, context=self.get_serializer_context()).data)

    @extend_schema(
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=SignalScoutEmissionSerializer(many=True),
                description="Findings this run emitted to the inbox, newest first.",
            ),
            404: OpenApiResponse(description="Run not found or not visible to this project."),
        },
        summary="List a run's emitted findings",
        description=(
            "Return the findings a `SignalScoutRun` emitted to the inbox, newest first — one row per emit "
            "with its `description` (the finding text as surfaced), `severity`, and "
            "the deterministic `source_id` that joins back to the underlying signal. Lets a team and its "
            "agents see *what* a run surfaced without parsing `emitted_finding_ids` or scanning the signal "
            "store. Strictly team-scoped — a run UUID belonging to another team returns 404."
        ),
        operation_id="signals_scout_runs_emissions",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="emissions",
        required_scopes=["signal_scout:read"],
        pagination_class=None,
    )
    def emissions(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)
        team_id = _canonical_team_id(self)
        # Team-scope the run lookup first so a foreign-team UUID is a clean 404, not an empty list.
        if not SignalScoutRun.objects.filter(id=run_id, team_id=team_id).exists():
            raise exceptions.NotFound()
        # `-id` is the tie-breaker for rows sharing an `emitted_at` (the PK is a time-ordered
        # uuid7, so it sorts consistently with creation order). The hard cap bounds the response:
        # emissions per run are small in practice but nothing in the schema enforces that, so a
        # retry-heavy run shouldn't be able to produce an unbounded payload.
        emissions = SignalScoutEmission.objects.filter(scout_run_id=run_id, team_id=team_id).order_by(
            "-emitted_at", "-id"
        )[:MAX_EMISSIONS_PER_RUN]
        return Response(SignalScoutEmissionSerializer(emissions, many=True).data)

    @validated_request(
        query_serializer=RecentEmissionsQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutEmissionSerializer(many=True),
                description="Recent emitted findings across every run on the team, newest first.",
            ),
        },
        summary="List recent emitted findings across all runs",
        description=(
            "Return the team's recently emitted scout findings across *every* run, newest first — the "
            "cross-run counterpart to the per-run `emissions` action. Each row carries its `run_id`, so "
            "you can regroup by run without first listing runs and fanning out one `emissions` call each. "
            "Pass `skill_name` to scope to a single scout, and `date_from` / `date_to` (a half-open window "
            "on `emitted_at`) to bound or paginate — set `date_to` to the oldest emission's `emitted_at` to "
            "walk back past the limit. Pure Postgres, no ClickHouse round-trip. Capped at "
            f"{MAX_RECENT_EMISSIONS_LIMIT} rows (default {DEFAULT_RECENT_EMISSIONS_LIMIT})."
        ),
        operation_id="signals_scout_runs_recent_emissions",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="emissions/recent",
        required_scopes=["signal_scout:read"],
        pagination_class=None,
    )
    def recent_emissions(self, request: Request, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        team_id = _canonical_team_id(self)
        limit = validated.get("limit") or DEFAULT_RECENT_EMISSIONS_LIMIT

        qs = SignalScoutEmission.objects.filter(team_id=team_id)
        if validated.get("date_from"):
            qs = qs.filter(emitted_at__gte=validated["date_from"])
        if validated.get("date_to"):
            qs = qs.filter(emitted_at__lt=validated["date_to"])
        if validated.get("skill_name"):
            qs = qs.filter(scout_run__skill_name=validated["skill_name"])

        emissions = qs.order_by("-emitted_at", "-id")[:limit]
        return Response(SignalScoutEmissionSerializer(emissions, many=True).data)

    @extend_schema(
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=ScoutEmissionReportLinkSerializer(many=True),
                description="Per-finding inbox report links for this run, newest finding first.",
            ),
            404: OpenApiResponse(description="Run not found or not visible to this project."),
        },
        summary="List the inbox reports a run's findings linked to",
        description=(
            "Best-effort reverse of the report -> signals link. For each finding the run emitted, resolve "
            "the inbox `SignalReport` (if any) its underlying signal grouped into by walking the deterministic "
            "`source_id` back through the signal store. `report` is null when the finding hasn't grouped into a "
            "report yet, was de-duplicated away, or its signal was deleted. Lets the scout UI surface which "
            "inbox report a finding contributed to — the reverse of the report's evidence list. Strictly "
            "team-scoped — a run UUID belonging to another team returns 404."
        ),
        operation_id="signals_scout_runs_emission_reports",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="emissions/reports",
        # This action returns report titles, so it requires `inbox:read` (the scope
        # `SignalReportViewSet` gates report reads on) on top of `signal_scout:read` —
        # otherwise a scout-only token could read titles it can't reach canonically.
        required_scopes=["signal_scout:read", "inbox:read"],
        pagination_class=None,
    )
    def emission_reports(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)
        team_id = _canonical_team_id(self)
        # Team-scope the run lookup first so a foreign-team UUID is a clean 404, not an empty list.
        if not SignalScoutRun.objects.filter(id=run_id, team_id=team_id).exists():
            raise exceptions.NotFound()

        emissions = list(
            SignalScoutEmission.objects.filter(scout_run_id=run_id, team_id=team_id).order_by("-emitted_at", "-id")[
                :MAX_EMISSIONS_PER_RUN
            ]
        )
        canonical_team = self.team.parent_team or self.team
        links = _resolve_emission_report_links(team_id, canonical_team, emissions, log_context={"run_id": str(run_id)})
        return Response(ScoutEmissionReportLinkSerializer(links, many=True).data)

    @validated_request(
        request_serializer=ScoutRunIdsBatchRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutEmissionSerializer(many=True),
                description="Findings emitted across all requested runs, newest first.",
            ),
        },
        summary="List emitted findings for many runs at once",
        description=(
            "Batched form of the per-run emissions endpoint: return the findings every requested "
            "`SignalScoutRun` emitted, flattened newest-first, in a single request. Each row carries its "
            "`run_id`, so the caller can regroup by run. The findings UI uses this to load the whole "
            "recent window in one round-trip instead of one request per run. Strictly team-scoped — run "
            "ids belonging to another team contribute no rows (no per-run 404; one stale id never fails "
            "the batch)."
        ),
        operation_id="signals_scout_runs_emissions_batch",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="emissions/batch",
        required_scopes=["signal_scout:read"],
        pagination_class=None,
    )
    def emissions_batch(self, request: Request, **kwargs) -> Response:
        run_ids = request.validated_data["run_ids"]
        team_id = _canonical_team_id(self)
        # `team_id` is the tenant guard, so a foreign run id simply matches no rows — no per-run
        # existence check. One global cap bounds the payload (realistic fleets stay well under it).
        emissions = SignalScoutEmission.objects.filter(scout_run_id__in=run_ids, team_id=team_id).order_by(
            "-emitted_at", "-id"
        )[:MAX_EMISSIONS_PER_BATCH]
        return Response(SignalScoutEmissionSerializer(emissions, many=True).data)

    @validated_request(
        request_serializer=ScoutRunIdsBatchRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutEmissionReportLinkSerializer(many=True),
                description="Per-finding inbox report links across all requested runs, newest finding first.",
            ),
        },
        summary="List the inbox reports many runs' findings linked to",
        description=(
            "Batched form of the per-run emission-reports endpoint. For every finding the requested runs "
            "emitted, resolve the inbox `SignalReport` (if any) its signal grouped into — all in a single "
            "ClickHouse round-trip rather than one query per run, which is what made the findings page "
            "slow to open. `report` is null when a finding hasn't grouped yet, was de-duplicated, or its "
            "signal was deleted. Strictly team-scoped — run ids belonging to another team contribute no "
            "rows."
        ),
        operation_id="signals_scout_runs_emission_reports_batch",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="emissions/reports/batch",
        # Returns report titles, so it requires `inbox:read` on top of `signal_scout:read` — same as the
        # per-run `emission_reports` action; a scout-only token must not read titles it can't reach.
        required_scopes=["signal_scout:read", "inbox:read"],
        pagination_class=None,
    )
    def emission_reports_batch(self, request: Request, **kwargs) -> Response:
        run_ids = request.validated_data["run_ids"]
        team_id = _canonical_team_id(self)
        emissions = list(
            SignalScoutEmission.objects.filter(scout_run_id__in=run_ids, team_id=team_id).order_by(
                "-emitted_at", "-id"
            )[:MAX_EMISSIONS_PER_BATCH]
        )
        canonical_team = self.team.parent_team or self.team
        links = _resolve_emission_report_links(
            team_id, canonical_team, emissions, log_context={"run_count": len(run_ids)}
        )
        return Response(ScoutEmissionReportLinkSerializer(links, many=True).data)

    @validated_request(
        request_serializer=EmitFindingRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=EmitFindingResponseSerializer, description="Finding emitted, or skipped by a preflight gate."
            ),
            400: OpenApiResponse(description="Invalid emit shape (description, evidence cap)."),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Emit a finding for a run",
        description=(
            "Fire `emit_signal` with `source_product = signals_scout`. The `finding_id` is baked into the "
            "deterministic `Signal.source_id = run:<id>:finding:<id>` for traceability, but this is NOT "
            "idempotent — a second call with the same `finding_id` emits a second signal, so do not retry "
            "an emit that may have already succeeded."
        ),
        operation_id="signals_scout_emit_signal",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="emit-signal",
        required_scopes=["signal_scout_internal:write"],
        pagination_class=None,
    )
    def emit_signal(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)

        run = (
            SignalScoutRun.objects.select_related("scout_config", "task_run")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {"status": f"Findings can only be emitted on in-progress runs (current: {run.task_run.status})."}
            )

        data = request.validated_data
        time_range = data.get("time_range")
        time_range_tuple: tuple[str, str] | None = None
        if time_range:
            time_range_tuple = (time_range["date_from"], time_range["date_to"])

        evidence_payload = data.get("evidence") or []
        evidence = [
            EvidenceEntry(
                source_product=entry["source_product"],
                summary=entry["summary"],
                entity_id=entry.get("entity_id"),
            )
            for entry in evidence_payload
        ]

        try:
            result = emit_finding_sync(
                team=self.team,
                run=run,
                description=data["description"],
                evidence=evidence,
                hypothesis=data.get("hypothesis") or None,
                severity=data.get("severity") or None,
                dedupe_keys=data.get("dedupe_keys") or None,
                time_range=time_range_tuple,
                mcp_trace_id=data.get("mcp_trace_id") or None,
                finding_id=data.get("finding_id") or None,
                tags=data.get("tags") or None,
            )
        except InvalidEmitError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})

        return Response(
            EmitFindingResponseSerializer(
                {
                    "finding_id": result.finding_id,
                    "emitted": result.emitted,
                    "skipped_reason": result.skipped_reason,
                    "remediation": result.remediation,
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    def _resolve_in_progress_run(self, kwargs: dict, *, required_tool: str) -> SignalScoutRun:
        """Resolve the run for a report-channel write action: team-scoped lookup + the same in-progress
        guard `emit_signal` uses, plus the `allowed_tools` opt-in gate. A report is authored *during* a
        run, so a finished run can't author one.

        The report channel is opt-in by `allowed_tools`. Tool *exposure* is already gated at the scope
        layer — the runner grants the `signals_scout_reports` posture (which carries
        `signal_scout_report:write`, the scope these actions require) only when the skill opted in, so a
        non-opted scout never sees the tools and its token can't satisfy `required_scopes`. This server-side
        check is the matching fail-closed gate on the write itself: reject unless the run's skill lists
        `required_tool` in its `allowed_tools`, so the two enforcement layers can't drift."""
        run_id = _parse_run_id_or_404(kwargs)

        run = (
            SignalScoutRun.objects.select_related("scout_config", "task_run", "team")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {"status": f"Reports can only be authored on in-progress runs (current: {run.task_run.status})."}
            )
        self._assert_report_tool_opted_in(run, required_tool)
        return run

    def _resolve_own_in_progress_run(self, request: Request, kwargs: dict, *, required_tool: str) -> SignalScoutRun:
        """`_resolve_in_progress_run`, narrowed to the run the caller's sandbox token was minted for.

        Team scoping alone lets a run name a sibling's id and write, list or cancel checks under
        that sibling's task. Answered as 404 like another team's run, so a caller learns nothing
        about a run it may not touch. A caller with no bound task is unaffected, the internal scope
        being server-mint-only.
        """
        run = self._resolve_in_progress_run(kwargs, required_tool=required_tool)
        bound_task_id = _sandbox_bound_task_id(request)
        if bound_task_id is not None and bound_task_id != run.task_run.task_id:
            raise exceptions.NotFound()
        return run

    def _assert_report_tool_opted_in(self, run: SignalScoutRun, required_tool: str) -> None:
        """Fail closed unless the run's skill opted into `required_tool` via `allowed_tools`. Loads the
        exact skill version the run snapshotted so the gate matches what actually ran; a missing/unloadable
        skill is treated as not-opted-in (deny)."""
        # `run.team` is the canonical team the run was resolved on (the query above filters on
        # `_canonical_team_id`), and is where the scout's `LLMSkill` rows are seeded.
        try:
            skill = load_skill_for_run(run.team, run.skill_name, version=run.skill_version)
        except SkillNotFoundError:
            raise exceptions.PermissionDenied(
                f"Report channel is opt-in; skill '{run.skill_name}' (v{run.skill_version}) could not be "
                "resolved to verify its allowed_tools."
            )
        if required_tool not in skill.allowed_tools:
            raise exceptions.PermissionDenied(
                f"Report channel is opt-in: skill '{run.skill_name}' must list '{required_tool}' in its "
                "allowed_tools to use this tool."
            )

    @validated_request(
        request_serializer=ScoutEmitReportRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=EmitReportResponseSerializer,
                description=(
                    "Report authored (READY/PENDING_INPUT/suppressed), skipped by a preflight gate, or refused "
                    "because an open report already names a source issue."
                ),
            ),
            400: OpenApiResponse(description="Invalid report shape (empty title/summary/evidence, bad actionability)."),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Author a full report for a run",
        description=(
            "The second emit channel: author a complete `SignalReport` directly instead of emitting a weak "
            "signal. The report passes the safety judge, then surfaces at the status the scout's `actionability` "
            "call implies (or is suppressed). Backing `evidence` is written as bound signals so the report "
            "behaves like a pipeline report. Safe to retry: resending an emission returns the report the first "
            "call authored (`idempotent_replay` true) rather than a second one, keyed on `idempotency_key` or, "
            "without one, on the report's content. Use `reports` to find a report from an earlier run and "
            "`edit-report` to update it instead of authoring a near-duplicate. A report for a GitHub issue "
            "that an open report already names is refused with `source_issue_already_reported` and that "
            "report's id, unless a `follow_up_of`, `part_of`, `depends_on` or `recurrence_of` link names it."
        ),
        operation_id="signals_scout_emit_report",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="emit-report",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    @trial_state_errors()
    def emit_report(self, request: Request, **kwargs) -> Response:
        run = self._resolve_in_progress_run(kwargs, required_tool="emit_report")
        # `run.team` is the canonical (parent) team the run was resolved on; a child-environment
        # request's `self.team` would mismatch the run's owner and trip `_assert_team_owns_run`.
        result = emit_report_from_validated_data(
            team=run.team, author=ScoutRunReportAuthor(run=run), data=request.validated_data
        )
        return Response(emit_report_response_data(result), status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=EditReportRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(response=EditReportResponseSerializer, description="Report edited."),
            400: OpenApiResponse(description="Nothing to edit, empty note, or report not found for this project."),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Edit an existing report for a run",
        description=(
            "Rewrite a report's title/summary, append a note or fresh evidence, set its suggested "
            "reviewers, and/or point it at another repository. Can target "
            "ANY of the project's inbox reports, not just scout-authored ones — so the edit is attributed to "
            "this scout. Reviewers and repository are how you rescue a report that surfaced routed to no one "
            "or against the wrong codebase: each replaces what the report holds and re-runs autostart, so a "
            "report that was missing a qualifying reviewer or a repository can open a draft PR. The response "
            "carries the repository the report holds after the edit, and the call fails when a repository it "
            "named did not land. "
            "Set `actionability` and/or `priority` (each with its explanation) when new evidence changed "
            "your judgment: each replaces the report's decision and re-runs autostart, without changing "
            "the report's inbox status. `tags` replaces the report's slug tags, and an omitted `tags` keeps them. "
            "Title/summary edits are best-effort: the pipeline may later re-research them. "
            "Set `supersedes_implementation` alongside a rewrite when the fix changed. Verified automated "
            "predecessor PRs close only after the replacement completes with verified open PRs. "
            "Set `pull_requests` to link a fix that already exists, so the report resolves when it merges."
        ),
        operation_id="signals_scout_edit_report",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="edit-report",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    @trial_state_errors()
    def edit_report(self, request: Request, **kwargs) -> Response:
        run = self._resolve_in_progress_run(kwargs, required_tool="edit_report")
        data = request.validated_data
        try:
            proposal = None
            if data.get("expected_reviewers") is not None:
                proposal = ReviewerProposal(
                    expected_state=ReviewerState.model_validate(data["expected_reviewers"]),
                    source="scout_edit",
                    outcome=data.get("reviewer_outcome", "selected"),
                    retry_reason=data.get("reviewer_retry_reason"),
                    outcome_reason=data.get("reviewer_outcome_reason"),
                )
            result = edit_report_sync(
                # Canonical team, as in `emit_report` above — avoids a child-env `_assert_team_owns_run` trip.
                team=run.team,
                author=ScoutRunReportAuthor(run=run),
                report_id=data["report_id"],
                reviewer_proposal=proposal,
                title=data.get("title"),
                summary=data.get("summary"),
                brief=data.get("brief"),
                append_note=data.get("append_note"),
                append_evidence=_to_report_evidence(data.get("append_evidence")),
                suggested_reviewers=_to_reviewer_inputs(data.get("suggested_reviewers")),
                repository=data.get("repository"),
                charts=_to_report_charts(data.get("charts")),
                metrics=_to_report_metrics(data.get("metrics")),
                suggested_prompts=data.get("suggested_prompts"),
                links=_to_report_links(data.get("links")),
                supersedes_implementation=bool(data.get("supersedes_implementation")),
                corroboration_only=bool(data.get("corroboration_only")),
                actionability=data.get("actionability"),
                actionability_explanation=data.get("actionability_explanation"),
                already_addressed=data.get("already_addressed"),
                priority=data.get("priority"),
                priority_explanation=data.get("priority_explanation"),
                tags=data.get("tags"),
                source_issues=_to_source_issue_urls(data.get("source_issues")),
                pull_requests=data.get("pull_requests"),
            )
        except (InvalidScoutReportError, ReviewerWriteError, ValueError) as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(
            EditReportResponseSerializer(
                {
                    "report_id": result.report_id,
                    "updated_fields": result.updated_fields,
                    "note_appended": result.note_appended,
                    "evidence_appended": result.evidence_appended,
                    "links_appended": result.links_appended,
                    "source_issues_appended": result.source_issues_appended,
                    "pull_requests_linked": result.pull_requests_linked,
                    "reviewers_set": result.reviewers_set,
                    "repository_set": result.repository_set,
                    "repository": result.repository,
                    "charts_set": result.charts_set,
                    "metrics_set": result.metrics_set,
                    "suggested_prompts_set": result.suggested_prompts_set,
                    "tags_set": result.tags_set,
                    "is_content_revision": result.is_content_revision,
                    "content_revision_count": result.content_revision_count,
                    "supersedes_implementation": result.supersedes_implementation,
                    "corroboration_collapsed": result.corroboration_collapsed,
                    "decision_fields_set": list(result.decision_fields_set),
                    "warnings": [{"field": w.field, "message": w.message} for w in result.warnings],
                    "quality_hints": [dataclasses.asdict(hint) for hint in result.quality_hints],
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=RecordStructuredOutputRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=RecordStructuredOutputResponseSerializer,
                description="All records validated against the configured schema and recorded as events.",
            ),
            400: OpenApiResponse(
                description=(
                    "No structured_output_schema configured for this scout, the channel is off (dry-run "
                    "scout, org AI-processing consent missing, or the signals_scout source disabled), a "
                    "record failed schema validation (nothing written), or a batch/size cap was exceeded."
                )
            ),
            404: OpenApiResponse(description="Run not found for this project."),
            503: OpenApiResponse(
                description=(
                    "The records validated but event delivery failed; nothing was recorded. Retry the "
                    "same call — delivery is idempotent, so a retry cannot double-count."
                )
            ),
        },
        summary="Record structured output for a run",
        description=(
            "The structured-output channel: record schema-validated records this run produced. Opt-in via "
            "the scout config's `structured_output_schema` (a JSON Schema describing one record) — without "
            "it the call fails closed, as it does for a dry-run scout (emit off). All-or-nothing: any "
            "invalid record fails the whole call with nothing written, so fix and resubmit the batch. Each "
            "accepted record lands in the project's event stream as a `$scout_structured_output` event — "
            "query them like any event (insights, SQL over `events`). Recording is idempotent: event ids "
            "are deterministic, so resubmitting an identical batch (e.g. retrying after a 503) cannot "
            "double-count."
        ),
        operation_id="signals_scout_record_output",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="record-output",
        required_scopes=["signal_scout_internal:write"],
        pagination_class=None,
    )
    def record_output(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)

        run = (
            SignalScoutRun.objects.select_related("scout_config", "task_run", "team")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {
                    "status": (
                        f"Structured output can only be recorded on in-progress runs (current: {run.task_run.status})."
                    )
                }
            )
        records = [
            StructuredOutputRecord(payload=entry["payload"], subject=entry.get("subject") or None)
            for entry in request.validated_data["records"]
        ]
        try:
            # `run.team` is the canonical team the run was resolved on, as in `emit_report`.
            result = record_structured_output_sync(team=run.team, run=run, records=records)
        except InvalidStructuredOutputError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        except StructuredOutputDeliveryError as exc:
            raise _StructuredOutputDeliveryFailed(detail=str(exc))
        return Response(
            RecordStructuredOutputResponseSerializer(
                {"recorded_count": result.recorded_count, "record_ids": result.record_ids}
            ).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=SendScoutMessageRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=SendScoutMessageResponseSerializer,
                description=(
                    "The call was accepted. `outcome` says whether the message was queued, replaced a queued "
                    "message, or was refused as a duplicate or over the scout's limit."
                ),
            ),
            400: OpenApiResponse(
                description=(
                    "The run is not in progress, the route is unknown, the report is missing, not in this project "
                    "or not written or edited by this run, the report is not surfaced, the safety judge rejected the "
                    "title or body, or a field is malformed. "
                    "The message says what to fix."
                )
            ),
            404: OpenApiResponse(description="Run not found for this project, or scout messaging is off."),
        },
        summary="Send a message through an owner-set route",
        description=(
            "Ask to message a person or channel through one of the scout config's routes "
            "(`output_destinations.messages`). Name the route `key`, never a recipient. Outside a dry run the "
            "message must point at a report this run wrote or edited. Nothing is posted during the run: the "
            "message is queued and sent when the run ends, and a second call with the same route and "
            "`dedupe_key` replaces it. Each scout has its own limit on messages in any 24 hours, set on its "
            "config, and a route and key sent in the last 30 days is refused as a duplicate."
        ),
        operation_id="signals_scout_send_message",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="send_message",
        required_scopes=["signal_scout_internal:write"],
        pagination_class=None,
    )
    def send_message(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)

        run = (
            SignalScoutRun.objects.select_related("scout_config", "task_run", "team")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        bound_task_id = _sandbox_bound_task_id(request)
        if bound_task_id is not None and bound_task_id != run.task_run.task_id:
            raise exceptions.NotFound()
        if not scout_send_message_enabled(run.team):
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {"status": f"Messages can only be sent from in-progress runs (current: {run.task_run.status})."}
            )
        data = request.validated_data
        try:
            # `run.team` is the canonical team the run was resolved on, as in `emit_report`.
            result = send_message_sync(
                team=run.team,
                run=run,
                route_key=data["route"],
                report_id=data.get("report_id") or None,
                title=data["title"],
                body=data["body"],
                dedupe_key=data["dedupe_key"],
            )
        except InvalidMessageError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(
            SendScoutMessageResponseSerializer(
                {
                    "outcome": str(result.outcome),
                    "message_id": result.message_id,
                    "recent_dedupe_keys": list(result.recent_dedupe_keys),
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        parameters=[_RUN_ID_PATH_PARAMETER],
        request_serializer=LighthouseAuditRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=LighthouseAuditResponseSerializer,
                description="The audit ran and the reduced report is attached.",
            ),
            400: OpenApiResponse(
                description=(
                    "The url is not on an allowed host, is not https, redirected off the allowed hosts "
                    "(the login-wall case), the run is not in progress, or the run has spent its audit "
                    "budget. Also returned when the page could not be loaded at all. Every message ends "
                    "with how many audits the run has left, so a rejection is distinguishable from an "
                    "exhausted budget."
                )
            ),
            404: OpenApiResponse(description="No such run in this project, or the run belongs to a different scout."),
            429: OpenApiResponse(description="Audit rate limit exceeded; retry later."),
            501: OpenApiResponse(description="Lighthouse audits are not configured on this deployment."),
            503: OpenApiResponse(
                description=(
                    "The browser fleet is at capacity, so no audit ran and the run keeps the slot. Retry later."
                )
            ),
        },
        summary="Run a Lighthouse audit for a run",
        description=(
            "Load one page in a real browser and return what makes it slow — most usefully the element "
            "the browser chose as the Largest Contentful Paint, and where the LCP time went. Field data "
            "says a route is slow; this says which element and why, so a finding can name it instead of "
            "guessing from source. Restricted to public PostHog pages: the browser signs in to nothing, "
            "so a page behind a login would report the login screen's numbers. One throttled cold load "
            "is not a p75 over real users — corroborate a field finding with it, never replace one. "
            f"Capped at {MAX_AUDITS_PER_RUN} audits per run."
        ),
        operation_id="signals_scout_lighthouse_audit",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="lighthouse-audit",
        required_scopes=["signal_scout_internal:write"],
        pagination_class=None,
    )
    def lighthouse_audit(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)
        run = (
            SignalScoutRun.objects.select_related("task_run")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        # A sandbox token is minted for one run, so it may only spend that run's budget. Team
        # scoping alone leaves the cap per-run in name only: a scout can list its siblings, and
        # spending each one's five slots costs five more browser sessions every time. Answered as
        # 404 like another team's run, so a caller learns nothing about a run it may not touch.
        # A caller with no bound task is unaffected, the internal scope being server-mint-only.
        bound_task_id = _sandbox_bound_task_id(request)
        if bound_task_id is not None and bound_task_id != run.task_run.task_id:
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {"status": f"An audit can only run on an in-progress run (current: {run.task_run.status})."}
            )

        # Validate before reserving. A bad host, an http url, a team without the capability, or a
        # deployment with no Browserless costs nothing to reject, so none of them should cost a
        # slot — a scout that misread the host rule would otherwise burn its whole budget in five
        # instant round-trips and then be told it had spent it on audits.
        try:
            prepared = prepare_lighthouse_audit(
                team_id=_canonical_team_id(self),
                url=request.validated_data["url"],
                form_factor=request.validated_data["form_factor"],
            )
        except InvalidLighthouseTargetError as exc:
            # The count rides in the message rather than a sibling field: the error body is
            # rendered into `{type, code, detail, attr}`, so an extra key would not reach the
            # scout — and telling a rejection apart from an exhausted budget is the whole point.
            raise exceptions.ValidationError(
                {"detail": f"{exc} ({self._audits_left(run)} of {MAX_AUDITS_PER_RUN} audits still available.)"}
            )
        except LighthouseUnavailableError as exc:
            raise _LighthouseNotConfigured(detail=str(exc))

        # Reserve under the run row's lock, so two concurrent calls can't both take the last slot.
        # From here a browser load is about to happen, so the slot is spent whatever the outcome —
        # a scout retrying a page that cannot be loaded is the runaway case the cap exists for.
        with transaction.atomic():
            # `all_teams` because the run's team was already verified above, matching how the
            # structured-output channel reserves its own per-run cap.
            locked = SignalScoutRun.all_teams.select_for_update(of=("self",)).filter(pk=run.pk).first()
            if locked is None:
                raise exceptions.NotFound()
            metadata = dict(locked.metadata or {})
            remaining = audits_remaining_for_run(metadata)
            if remaining <= 0:
                raise exceptions.ValidationError(
                    {
                        "detail": (
                            f"This run has spent its {MAX_AUDITS_PER_RUN} Lighthouse audits "
                            "(0 still available). Work from the field data and what you already measured."
                        ),
                    }
                )
            metadata[RUN_AUDIT_COUNT_KEY] = MAX_AUDITS_PER_RUN - remaining + 1
            locked.metadata = metadata
            locked.save(update_fields=["metadata"])

        spent_message = f"({remaining - 1} of {MAX_AUDITS_PER_RUN} audits still available.)"
        try:
            audit = execute_lighthouse_audit(prepared)
        except InvalidLighthouseTargetError as exc:
            raise exceptions.ValidationError({"detail": f"{exc} {spent_message}"})
        except LighthouseAuditFailedError as exc:
            raise exceptions.ValidationError({"detail": f"{exc} {spent_message}"})
        except LighthouseFleetBusyError as exc:
            # No browser was started, so the reservation above bought nothing. Give the slot back
            # rather than letting a busy fleet eat a run's whole budget in five instant refusals.
            self._refund_audit(run)
            raise _LighthouseFleetBusy(
                detail=f"{exc} ({self._audits_left(run)} of {MAX_AUDITS_PER_RUN} audits still available.)"
            )

        payload = audit.as_dict()
        payload["audits_remaining"] = remaining - 1
        return Response(LighthouseAuditResponseSerializer(payload).data, status=status.HTTP_200_OK)

    @staticmethod
    def _refund_audit(run: SignalScoutRun) -> None:
        """Hand back a slot reserved for a browser load that never happened.

        Re-read under the row lock rather than decrementing the count this request computed: a
        concurrent audit on the same run may have reserved its own slot in between, and writing
        back a stale total would hand that one back too.
        """
        with transaction.atomic():
            locked = SignalScoutRun.all_teams.select_for_update(of=("self",)).filter(pk=run.pk).first()
            if locked is None:
                return
            metadata = dict(locked.metadata or {})
            spent = metadata.get(RUN_AUDIT_COUNT_KEY)
            if not isinstance(spent, int) or spent <= 0:
                return
            metadata[RUN_AUDIT_COUNT_KEY] = spent - 1
            locked.metadata = metadata
            locked.save(update_fields=["metadata"])
            run.metadata = metadata

    @staticmethod
    def _audits_left(run: SignalScoutRun) -> int:
        """Budget left on a run, for a rejection that spent none of it. Told the remaining count
        on every path, a scout can tell "you asked for the wrong thing" from "you are out"."""
        return audits_remaining_for_run(run.metadata or {})

    def _assert_report_checks_available(self, request: Request, report_id: str) -> None:
        private = trial_store_for_request(request, _canonical_team_id(self))
        if private is not None:
            with trial_state_errors():
                report = private.get_report(report_id)
            if report is not None and report.source_report_id is None:
                raise exceptions.ValidationError(
                    {"detail": "Follow-up checks are unavailable for reports emitted in private trials."}
                )

    @validated_request(
        request_serializer=CreateReportCheckRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(response=ScoutCheckSummarySerializer, description="Check written on the report."),
            400: OpenApiResponse(
                description=(
                    "The report does not exist for this project, the config does not match the kind, the "
                    "named metric is not on the report, or the report is already at its check limit."
                )
            ),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Write a follow-up check on a report",
        description=(
            "Schedule a re-measurement of a report's claim, so whether the fix held becomes a stored fact "
            "instead of something a future run has to remember to look for. A `metric_threshold` check runs "
            "one bounded Trends query and compares the result. An `agent` check runs a scout instead, for a "
            "claim no single number settles."
        ),
        operation_id="signals_scout_report_check_create",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="report-check-create",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    def report_check_create(self, request: Request, **kwargs) -> Response:
        run = self._resolve_own_in_progress_run(request, kwargs, required_tool="edit_report")
        data = request.validated_data
        try:
            check = create_report_check(
                # `run.team` is the canonical team the run was resolved on, as in `emit_report`.
                team=run.team,
                run=run,
                report_id=str(data["report_id"]),
                title=data["title"],
                rationale=data.get("rationale", ""),
                kind=data["kind"],
                config=data["config"],
                next_run_at=data["next_run_at"],
                expires_at=data["expires_at"],
                run_interval_minutes=data.get("run_interval_minutes"),
                runs_remaining=data["runs_remaining"],
            )
        except InvalidCheckWriteError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(ScoutCheckSummarySerializer(dataclasses.asdict(check)).data, status=status.HTTP_200_OK)

    @validated_request(
        query_serializer=ListReportChecksQuerySerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=ScoutCheckSummarySerializer(many=True), description="The report's checks, newest first."
            ),
            400: OpenApiResponse(description="The report does not exist for this project."),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="List a report's follow-up checks",
        description=(
            "Every check on one report, newest first. Read this before writing one: a report already "
            "carrying a check for the same claim needs no second one, and a report holds at most five open "
            "checks at a time."
        ),
        operation_id="signals_scout_report_checks_list",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["get"],
        url_path="report-checks",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    def report_checks(self, request: Request, **kwargs) -> Response:
        run = self._resolve_own_in_progress_run(request, kwargs, required_tool="edit_report")
        validated = getattr(request, "validated_query_data", {}) or {}
        self._assert_report_checks_available(request, str(validated["report_id"]))
        try:
            checks = list_report_checks(team=run.team, report_id=str(validated["report_id"]))
        except InvalidCheckWriteError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(
            ScoutCheckSummarySerializer([dataclasses.asdict(check) for check in checks], many=True).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        query_serializer=ListReportChecksQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutCheckSummarySerializer(many=True), description="The report's checks, newest first."
            ),
            400: OpenApiResponse(description="The report does not exist for this project."),
        },
        summary="List a report's follow-up checks",
        description=(
            "Every check on one report, newest first. The `report_id` is the only input. Read this before "
            "writing one: a report already carrying a check for the same claim needs no second one, and a "
            "report holds at most five open checks at a time."
        ),
        operation_id="signals_scout_report_check_list",
    )
    # nosemgrep: api-path-underscore -- matches the per-run path it replaces
    @action(
        detail=False,
        methods=["get"],
        url_path="report-checks",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    def report_check_list(self, request: Request, **kwargs) -> Response:
        # A read needs no run: the project scope is the tenant boundary, and the REST
        # report-checks endpoint shows the same rows to anyone who can read the report.
        validated = getattr(request, "validated_query_data", {}) or {}
        self._assert_report_checks_available(request, str(validated["report_id"]))
        try:
            checks = list_report_checks(team=_canonical_team(self), report_id=str(validated["report_id"]))
        except InvalidCheckWriteError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(
            ScoutCheckSummarySerializer([dataclasses.asdict(check) for check in checks], many=True).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=CancelReportCheckRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(response=ScoutCheckSummarySerializer, description="Check cancelled."),
            400: OpenApiResponse(
                description="The check does not exist for this project, or already finished and cannot be cancelled."
            ),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Cancel a follow-up check",
        description=(
            "Stop a check that is no longer worth running — the claim it re-measures has changed, or a "
            "better check replaces it. Results it already recorded stay on the report. A check that has "
            "already finished cannot be cancelled."
        ),
        operation_id="signals_scout_report_check_cancel",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="report-check-cancel",
        required_scopes=["signal_scout_report:write"],
        pagination_class=None,
    )
    def report_check_cancel(self, request: Request, **kwargs) -> Response:
        run = self._resolve_own_in_progress_run(request, kwargs, required_tool="edit_report")
        try:
            check = cancel_report_check(team=run.team, run=run, check_id=str(request.validated_data["check_id"]))
        except InvalidCheckWriteError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(ScoutCheckSummarySerializer(dataclasses.asdict(check)).data, status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=RecordCheckResultRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(
                response=RecordCheckResultResponseSerializer,
                description="Verdict recorded on the report, and the check advanced or retired.",
            ),
            400: OpenApiResponse(
                description=(
                    "The check does not exist for this project, already finished, waits for its report to "
                    "resolve, is measured by the coordinator rather than a run, runs on another scout, or is "
                    "neither waiting on a run nor due."
                )
            ),
            404: OpenApiResponse(description="Run not found for this project."),
        },
        summary="Record the verdict on a report check",
        description=(
            "Close the follow-up check this run was dispatched to answer. The run note carries the check id "
            "and what to establish; this call is the only thing that records the answer, so a run that "
            "investigates and says nothing leaves the check unanswered. The verdict lands on the report as a "
            "`check_result` entry people read in the inbox. `failed` retires the check, `passed` re-arms a "
            "recurring one, and `errored` retries it. `inconclusive` with the `awaiting_data` reason looks "
            "again later, and any other reason ends the check. Send the outcome you actually reached rather than "
            "the one that closes the loop. A run may close the check it was dispatched for, or a check on its own "
            "scout that is due or waiting on a run."
        ),
        operation_id="signals_scout_record_check_result",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["post"],
        url_path="check-result",
        required_scopes=["signal_scout_internal:write"],
        pagination_class=None,
    )
    def check_result(self, request: Request, **kwargs) -> Response:
        run_id = _parse_run_id_or_404(kwargs)

        run = (
            SignalScoutRun.objects.select_related("scout_config", "task_run", "team")
            .filter(team_id=_canonical_team_id(self), id=run_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        # A sandbox token is minted for one run, and a verdict is a claim recorded on a report, so
        # a run may only answer through its own row. Answered as 404 like another team's run, as
        # the audit action does. A caller with no bound task is unaffected, the internal scope
        # being server-mint-only.
        bound_task_id = _sandbox_bound_task_id(request)
        if bound_task_id is not None and bound_task_id != run.task_run.task_id:
            raise exceptions.NotFound()
        if run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
            raise exceptions.ValidationError(
                {
                    "status": (
                        f"A check result can only be recorded on an in-progress run (current: {run.task_run.status})."
                    )
                }
            )
        data = request.validated_data
        try:
            # `run.team` is the canonical team the run was resolved on, as in `emit_report`.
            result = record_check_result(
                team=run.team,
                run=run,
                check_id=str(data["check_id"]),
                outcome=data["outcome"],
                explanation=data["explanation"],
                observed_value=data.get("observed_value"),
                reason=data.get("reason"),
            )
        except InvalidCheckResultError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(
            RecordCheckResultResponseSerializer(
                {
                    "check_id": result.check_id,
                    "outcome": result.outcome,
                    "check_status": result.check_status,
                    "runs_remaining": result.runs_remaining,
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=SubmitMonitoringResultRequestSerializer,
        parameters=[_RUN_ID_PATH_PARAMETER],
        responses={
            200: OpenApiResponse(response=SubmitMonitoringResultResponseSerializer),
            400: OpenApiResponse(description="Invalid result or an assignment that is no longer eligible."),
            404: OpenApiResponse(description="The caller does not own this Monitoring run."),
            409: OpenApiResponse(description="A different result was already submitted for this assignment."),
        },
        summary="Submit the result of an authored Monitoring check",
        description=(
            "Submit the assigned Monitoring check's evidence and verdict while the scout is running. "
            "Only the owning Monitoring scout can call this endpoint. The server derives the check, "
            "attempt, definition, and fixed window from the run. Validation errors record nothing: "
            "correct the fields and retry in the same run. An identical accepted submission is idempotent. "
            "This records an evaluation and leaves the report in Monitoring."
        ),
        operation_id="signals_scout_submit_monitoring_result",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="monitoring_result",
        required_scopes=["signal_scout_monitoring:write"],
        pagination_class=None,
    )
    def monitoring_result(self, request: Request, **kwargs: object) -> Response:
        bound_task_id = _sandbox_bound_task_id(request)
        if bound_task_id is None:
            raise exceptions.NotFound()
        run = (
            SignalScoutRun.objects.for_team(_canonical_team_id(self))
            .select_related("task_run")
            .filter(id=_parse_run_id_or_404(kwargs), task_run__task_id=bound_task_id)
            .first()
        )
        if run is None:
            raise exceptions.NotFound()
        try:
            result = submit_monitoring_scout_result(run, MonitoringScoutResult.model_validate(request.validated_data))
        except MonitoringResultConflict as error:
            return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
        except (InvalidMonitoringResult, SignalReportCheck.DoesNotExist) as error:
            raise exceptions.ValidationError({"detail": str(error)}) from error
        return Response(
            SubmitMonitoringResultResponseSerializer(
                {"accepted": True, "result_id": result.id, "outcome": result.outcome}
            ).data
        )

    # `EvidenceEntrySerializer` is referenced for OpenAPI nested-schema discovery; keep
    # the import live so drf-spectacular registers it even if the runtime never imports
    # it directly inside this module.
    _EVIDENCE_SHAPE = EvidenceEntrySerializer


class SignalScratchpadViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Durable agent memories (`SignalScratchpad`) — read, write, and delete.

    Reads (`list`) use the public `signal_scout:read` scope by inheriting the
    viewset's `scope_object`. Writes (`create`, `forget`) elevate to the
    internal-only `signal_scratchpad_internal:write` scope — `forget` carries it
    on its `@action`, and `create` (a built-in DRF method) gets it via the
    `dangerously_get_required_scopes` hook below.

    The write scope is the scratchpad's own, not the wider `signal_scout_internal:write`,
    so the report pipeline's research and implementation runs can keep durable memory
    without also being handed `emit-signal` and `record-output`.
    """

    serializer_class = ScratchpadEntrySerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # `list` returns a raw newest-first array (capped at limit=1000 by the query serializer),
    # not a paginated wrapper. See SignalScoutRunViewSet for the same rationale.
    pagination_class = None

    def dangerously_get_required_scopes(self, request: Request, view) -> list[str] | None:
        # `create` is a default DRF action so it has no `@action` decorator to set
        # `required_scopes`; without this override the permission would resolve to
        # `signal_scout:write` (user-grantable) and let any team member with a PAK
        # write durable memories. Map it to the internal scope explicitly.
        if getattr(view, "action", None) == "create":
            return ["signal_scratchpad_internal:write"]
        return None

    @validated_request(
        query_serializer=SearchMemoryQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScratchpadEntrySerializer(many=True),
                description="Matching memory entries newest-first.",
            ),
        },
        summary="Search the scout scratchpad",
        description=(
            "Return `SignalScratchpad` entries for this project, newest-first. ILIKE matches on `content` "
            "and `key`; pass `key` instead for an exact single-entry lookup, `key_prefix` to keep the entries "
            "whose key starts with a prefix, and `skill_name` to keep the entries "
            "one scout (or `pipeline:*` stage) created. "
            "`date_from` / `date_to` are a half-open window on `updated_at` (`>= date_from`, "
            "`< date_to`); pass `date_to` (the `updated_at` of the oldest entry seen) on subsequent calls "
            "to walk past the cap. Entries whose `expires_at` has passed are excluded unless "
            "`include_expired=true`, and are hard-deleted by a daily janitor once their expiry is "
            "more than two weeks in the past. Pass `keys_only=true` to scan keys without pulling entry bodies, or "
            "`content_max_chars` to cap each `content` to a preview — both keep a wide orientation scan "
            "from returning every entry's full prose. Pass `content_offset` to start each `content` at a "
            "character, and page a long entry with the `content_next_offset` each entry returns. "
            "Pass `include_revisions=true` with `key` to also get the "
            "entry's earlier versions, newest first, including those of a deleted key. A `key` search also reports who last "
            "changed the entry, and returns an entry hidden only by its expiry as an `expired` marker with blank "
            "`content` instead of nothing. Results capped at 1000."
        ),
        operation_id="signals_scout_scratchpad_search",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        text = validated.get("text") or None
        date_from = validated.get("date_from")
        date_to = validated.get("date_to")
        keys_only = bool(validated.get("keys_only", False))
        content_max_chars = validated.get("content_max_chars")
        limit = validated.get("limit") or 20
        private = trial_store_for_request(request, _canonical_team_id(self))
        search = private.search_memory if private is not None else search_scratchpad
        # Private trial memory keeps no revisions, so a trial read never asks for them.
        team_kwargs: dict[str, Any] = (
            {}
            if private is not None
            else {
                "team_id": _canonical_team_id(self),
                "include_revisions": bool(validated.get("include_revisions", False)),
                "include_change_hints": True,
            }
        )
        with trial_state_errors():
            rows = search(
                **team_kwargs,
                text=text,
                key=validated.get("key") or None,
                key_prefix=validated.get("key_prefix") or None,
                skill_name=validated.get("skill_name") or None,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
                keys_only=keys_only,
                content_max_chars=content_max_chars,
                content_offset=validated.get("content_offset") or 0,
                include_expired=bool(validated.get("include_expired", False)),
            )
        return Response(ScratchpadEntrySerializer([row.as_dict() for row in rows], many=True).data)

    @validated_request(
        request_serializer=RememberRequestSerializer,
        responses={
            200: OpenApiResponse(response=ScratchpadEntrySerializer, description="Memory entry written or refreshed."),
            400: OpenApiResponse(
                description=(
                    "Invalid memory shape (empty key/content, key too long, an `expires_at` on a "
                    "`followup:` entry, or an unparseable `if_updated_at`). An unparseable or past "
                    "`expires_at` is dropped, not rejected."
                )
            ),
            409: OpenApiResponse(
                response=RememberConflictSerializer,
                description=(
                    "`if_updated_at` did not match: the entry changed since it was read, or no entry has "
                    "this key. Nothing was written."
                ),
            ),
        },
        summary="Remember a scratchpad entry",
        description=(
            "Upsert a memory keyed on `(team, key)`. Re-using a key updates the existing entry in place. "
            "A write carries the entry's whole state, so `expires_at` is set when passed and cleared when omitted. "
            "Pass `if_updated_at` to write only when the entry is still the one you read. A write onto an expired "
            "entry succeeds, and the response's `revived_expiry` reports the expiry it replaced."
        ),
        operation_id="signals_scout_scratchpad_remember",
    )
    def create(self, request: Request, *args, **kwargs) -> Response:
        data = request.validated_data
        team_id = _canonical_team_id(self)
        private = trial_store_for_request(request, team_id)
        if private is not None:
            try:
                with trial_state_errors():
                    entry = private.remember(
                        key=data["key"],
                        content=data["content"],
                        expires_at=data.get("expires_at"),
                        if_updated_at=data.get("if_updated_at"),
                    )
            except InvalidScratchpadError as error:
                raise exceptions.ValidationError({"detail": str(error)}) from error
            except ScratchpadConflictError as conflict:
                return _remember_conflict_response(conflict)
            return Response(ScratchpadEntrySerializer(entry.as_dict()).data)
        run_id = data.get("run_id") or None
        # `run_id` only stamps best-effort `created_by_run_id` lineage — a memory write must
        # never be lost over it. So an unverifiable `run_id` is dropped, not rejected: the
        # serializer coerces one it can't parse to None, and one that names no run on this project
        # is dropped here. The project check is what keeps `run_id` from creating a cross-team
        # `created_by_run_id` reference — the agent's MCP token pins us to a team, but `run_id`
        # is a free field on the body.
        if (
            run_id is not None
            and not SignalScoutRun.objects.filter(id=run_id, team_id=team_id)
            .exclude(metadata__has_key="scout_trial")
            .exists()
        ):
            run_id = None
        # Nothing usable came off the body, so fall back to the run the caller's sandbox token is
        # bound to. A scout copies `run_id` out of its prompt by hand and a share of those copies
        # arrive truncated, which used to cost the entry its run link; the token binding is the
        # server's own record of which run is writing, so lineage survives the typo.
        is_not_in_use = data["key"].startswith(NOT_IN_USE_KEY_PREFIX)
        # Resolved on every write, because a revision names the run that replaced an entry and a body
        # `run_id` can name any run on the project, including a sibling scout's.
        sandbox_run_id = run_id_for_sandbox_task(task_id=_sandbox_bound_task_id(request), team_id=team_id)
        if run_id is None:
            run_id = sandbox_run_id
        try:
            entry = remember(
                team_id=team_id,
                key=data["key"],
                content=data["content"],
                run_id=str(run_id) if run_id is not None else None,
                # Derived from the token's bound task, never from the body: a report-pipeline
                # stage has no run to point `run_id` at, and a writer that could name itself
                # could name a scout's skill instead.
                identity=pipeline_writer_identity(task_id=_sandbox_bound_task_id(request), team_id=team_id),
                expires_at=data.get("expires_at"),
                if_updated_at=data.get("if_updated_at"),
                changed_by_run_id=sandbox_run_id,
            )
        except InvalidScratchpadError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        except ScratchpadConflictError as conflict:
            return _remember_conflict_response(conflict)
        # Attributed to the token's run, not the body's: a body `run_id` can name any run on the
        # project, including a sibling scout's.
        if is_not_in_use and sandbox_run_id is not None:
            record_not_in_use_write(run_id=sandbox_run_id, team_id=team_id)
        return Response(ScratchpadEntrySerializer(entry.as_dict()).data, status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=ForgetRequestSerializer,
        responses={
            200: OpenApiResponse(response=ForgetResponseSerializer, description="Whether a row was removed."),
            403: OpenApiResponse(
                description="The caller is a memory upkeep scout run, which retires entries by expiry instead."
            ),
        },
        summary="Forget a scratchpad entry by key",
        description=(
            "Delete an entry by key. Returns `deleted=false` if no row matched. A memory upkeep scout run is "
            "refused, because it retires entries by expiry so their history stays readable."
        ),
        operation_id="signals_scout_scratchpad_forget",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="forget",
        required_scopes=["signal_scratchpad_internal:write"],
        pagination_class=None,
    )
    def forget(self, request: Request, **kwargs) -> Response:
        return self._forget_key(request, request.validated_data["key"])

    @validated_request(
        request_serializer=ForgetRequestSerializer,
        responses={
            200: OpenApiResponse(response=ForgetResponseSerializer, description="Whether a row was removed."),
            403: OpenApiResponse(description="The caller lacks editor access to skills."),
        },
        summary="Delete a scratchpad entry by key",
        description=(
            "Delete one scout memory by its exact key, so no scout reads it again. Use this to prune "
            "entries a skill change left stale. Returns `deleted=false` if no entry has that key. "
            "Requires editor access to skills, because the scratchpad steers the scout agents."
        ),
        operation_id="signals_scout_scratchpad_discard",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="discard",
        required_scopes=["signal_scout:write", "llm_skill:write"],
        pagination_class=None,
    )
    def discard(self, request: Request, **kwargs) -> Response:
        _assert_can_steer_scouts(
            self,
            "Deleting scout memories requires editor access to skills, since the scratchpad steers the scout agents.",
        )
        return self._forget_key(request, request.validated_data["key"], discard_history=True)

    def _forget_key(self, request: Request, key: str, *, discard_history: bool = False) -> Response:
        team_id = _canonical_team_id(self)
        private = trial_store_for_request(request, team_id)
        try:
            if private is not None:
                # A trial forget only touches its private overlay, but it is refused like a live one so
                # that a trial run behaves as the released scout would.
                if not discard_history:
                    assert_skill_may_forget(private.run.skill_name)
                with trial_state_errors():
                    removed = private.forget(key=key)
                return Response(ForgetResponseSerializer({"deleted": removed}).data)
            if discard_history:
                removed = discard(team_id=team_id, key=key)
                return Response(ForgetResponseSerializer({"deleted": removed}).data)
            task_id = _sandbox_bound_task_id(request)
            removed = forget(
                team_id=team_id,
                key=key,
                changed_by_run_id=run_id_for_sandbox_task(task_id=task_id, team_id=team_id),
                changed_by_identity=pipeline_writer_identity(task_id=task_id, team_id=team_id),
            )
        except ScratchpadForgetRefusedError as error:
            raise exceptions.PermissionDenied(str(error)) from error
        return Response(ForgetResponseSerializer({"deleted": removed}).data)


def _assert_can_steer_scouts(view: TeamAndOrgViewSetMixin, denial: str) -> None:
    # Bound to the CANONICAL team: scouts read the parent project's rows, so a child-environment
    # request must clear the parent's RBAC, mirroring `ScoutCanonicalTeamAccessPermission`.
    # (`view.user_access_control` binds to the URL team, hence the explicit construction.)
    canonical_team = view.team.parent_team or view.team
    access = UserAccessControl(user=cast(User, view.request.user), team=canonical_team)
    if not access.check_access_level_for_resource("llm_skill", "editor"):
        raise exceptions.PermissionDenied(denial)


class SignalScoutNoteViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Steering notes for the scout fleet (`SignalScoutNote`) — list, leave, and delete.

    Unlike the scratchpad (agent memory, write-gated to the sandbox), notes are the
    *inbound* channel: a team member — or an agent acting for one — leaves a note over the
    public MCP surface, and scout runs read it back as prior context. Reads sit on the
    user-grantable `signal_scout:read`. Writes are the prompt-injection surface the
    scratchpad's internal-only gate exists to block, so they demand skill-authoring-level
    authorization on both legs: API keys need `llm_skill:write` on top of
    `signal_scout:write` (see `dangerously_get_required_scopes`), and every writer must
    clear the same `llm_skill` RBAC editor bar that gates editing a scout's skill body
    (`_assert_can_steer_scouts`). A caller who can write a note could therefore already
    steer the fleet by editing its skills — notes add a cheaper channel, not new power.
    """

    serializer_class = ScoutNoteSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # `destroy` resolves the note through `_parse_run_id_or_404`, which reads the `id` kwarg.
    lookup_field = "id"
    # `list` returns a raw newest-first array (capped by the query serializer), not a
    # paginated wrapper. See SignalScoutRunViewSet for the same rationale.
    pagination_class = None

    def dangerously_get_required_scopes(self, request: Request, view) -> list[str] | None:
        # Both scopes are required (the permission ANDs them): `signal_scout:write` says the
        # key may act on the scout surface, `llm_skill:write` says it may author what a
        # privileged agent reads verbatim — the same capability as editing a scout's skill.
        if getattr(view, "action", None) in ("create", "destroy"):
            return ["signal_scout:write", "llm_skill:write"]
        return None

    def _assert_can_steer_scouts(self) -> None:
        _assert_can_steer_scouts(
            self,
            "Leaving or deleting scout notes requires editor access to skills, since notes steer the scout agents.",
        )

    def _report_to_note_on(self, request: Request, team_id: int, report_id: uuid.UUID | None) -> SignalReport | None:
        if report_id is None:
            return None
        # The note names the report and its activity log gains an entry, so the caller must be able
        # to edit reports, not only steer scouts.
        if not _may_write_reports(request, self, self.team.parent_team or self.team):
            raise exceptions.PermissionDenied("Leaving a note on a report requires edit access to inbox reports.")
        report = (
            SignalReport.objects.filter(team_id=team_id, id=report_id)
            .exclude(status=SignalReport.Status.DELETED)
            .first()
        )
        if report is None:
            raise exceptions.ValidationError({"report_id": "No report with this id in this project."})
        return report

    @validated_request(
        query_serializer=ScoutNotesQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutNoteSerializer(many=True),
                description="Matching notes newest-first.",
            ),
        },
        summary="List scout notes",
        description=(
            "Return the steering notes left for this project's scouts, newest first. Pass "
            "`skill_name` to get the notes addressed to one scout (or one pipeline audience, e.g. "
            "`pipeline:report-research`) plus the general (blank-target) fleet-wide notes — the shape "
            "a scout run reads at cold start. Omit `skill_name` to "
            "browse every note. Expired notes are excluded unless `include_expired=true`; "
            "`only_without_expiry=true` keeps only the standing notes that have no `expires_at`. "
            "`date_from` / `date_to` are a half-open window on `created_at` (`>= date_from`, "
            "`< date_to`); pass `date_to` (the `created_at` of the oldest note seen) to walk past "
            "the cap. Pass `text` to keep only the notes whose content contains it, "
            "case-insensitively. Results capped at 500."
        ),
        operation_id="signals_scout_notes_list",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        saved = saved_reads_for_request(request, _canonical_team_id(self))
        read_notes = saved.notes if saved is not None else list_notes
        rows = read_notes(
            **({} if saved is not None else {"team_id": _canonical_team_id(self)}),
            skill_name=validated.get("skill_name") or None,
            include_general=bool(validated.get("include_general", True)),
            include_expired=bool(validated.get("include_expired", False)),
            only_without_expiry=bool(validated.get("only_without_expiry", False)),
            date_from=validated.get("date_from"),
            date_to=validated.get("date_to"),
            limit=validated.get("limit") or DEFAULT_NOTES_LIST_LIMIT,
            content_max_chars=validated.get("content_max_chars"),
            text=validated.get("text") or None,
            exclude_origins=(
                ()
                if _may_read_reports(request, self, self.team.parent_team or self.team)
                # Every derived origin quotes report content (id, title, and the reviewer's / user's
                # text), so a caller without report read access must not see any of them.
                else SignalScoutNote.derived_origins()
            ),
        )
        return Response(ScoutNoteSerializer([row.as_dict() for row in rows], many=True).data)

    @validated_request(
        request_serializer=ScoutNoteCreateRequestSerializer,
        responses={
            201: OpenApiResponse(response=ScoutNoteSerializer, description="The note as created."),
            400: OpenApiResponse(description="Invalid note (empty content, oversized, bad skill_name target)."),
        },
        summary="Leave a note for the scouts",
        description=(
            "Leave a steering note the scout fleet reads on its next runs. Address it to one scout "
            "via `skill_name` (a configured scout), to one stage of the report pipeline via a reserved "
            "audience (`pipeline:report-research`), or omit it for a general note every scout sees. "
            "Each call creates a new note (no upsert); delete retires one. Attributed to the "
            "authenticated user."
        ),
        operation_id="signals_scout_notes_create",
    )
    def create(self, request: Request, *args, **kwargs) -> Response:
        self._assert_can_steer_scouts()
        data = request.validated_data
        # `request.user` is a real `User` under all three auth classes here; `pk` guards the
        # theoretical anonymous edge so attribution degrades to null instead of raising.
        created_by_id = request.user.pk if getattr(request.user, "pk", None) else None
        team_id = _canonical_team_id(self)
        report = self._report_to_note_on(request, team_id, data.get("report_id"))
        try:
            if report is None:
                note = leave_note(
                    team_id=team_id,
                    content=data["content"],
                    skill_name=data.get("skill_name") or "",
                    created_by_id=created_by_id,
                    expires_at=data.get("expires_at"),
                )
            else:
                attribution = resolve_request_attribution(request, team_id)
                note = leave_report_note(
                    team_id=team_id,
                    report=report,
                    text=data["content"],
                    skill_name=data.get("skill_name") or "",
                    created_by_id=created_by_id,
                    expires_at=data.get("expires_at"),
                    attribution=attribution,
                    mention_author_id=request_mention_author_id(request, attribution),
                )
        except InvalidNoteError as exc:
            raise exceptions.ValidationError({"detail": str(exc)})
        return Response(ScoutNoteSerializer(note.as_dict()).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=None,
        responses={
            204: OpenApiResponse(description="Note deleted."),
            404: OpenApiResponse(description="Note not found for this project."),
        },
        summary="Delete a scout note",
        description=(
            "Delete one note by its `id`, retiring it from every scout's view. Use this when a note "
            "has been acted on or no longer applies; time-boxed notes can instead carry an "
            "`expires_at` and retire themselves."
        ),
        operation_id="signals_scout_notes_destroy",
    )
    def destroy(self, request: Request, *args, **kwargs) -> Response:
        self._assert_can_steer_scouts()
        note_id = _parse_run_id_or_404(kwargs)
        removed = delete_note(team_id=_canonical_team_id(self), note_id=str(note_id))
        if not removed:
            raise exceptions.NotFound()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignalScoutMessageViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Read side of `scout-send-message`: the messages scouts asked to send, with their outcomes.

    Rides the user-grantable `signal_scout:read`, so owners and their agents can see what a dry run
    would have sent and why a message was dropped, and a run can check its scout's recent messages.
    A message describes a report, so its title, body and dedupe key are withheld from a caller who
    fails the reports read gate, as derived notes are. That caller cannot search by `text` either,
    because a filter on a withheld column answers whether a guess matches it.
    """

    serializer_class = ScoutMessageSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # A raw newest-first array capped by the query serializer. See SignalScoutRunViewSet.
    pagination_class = None

    @validated_request(
        query_serializer=ScoutMessagesQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutMessageSerializer(many=True), description="Matching messages newest-first."
            ),
            403: OpenApiResponse(description="`text` was passed by a caller who cannot read inbox reports."),
            404: OpenApiResponse(description="Scout messaging is off for this project."),
        },
        summary="List scout messages",
        description=(
            "Return the messages this project's scouts asked to send through their routes, newest first, "
            "including dry runs and dropped messages, each with its Slack deliveries. Filter by `skill_name`, "
            "`route`, `status`, `run_id`, `report_id`, a half-open `date_from` / `date_to` window on "
            "`created_at`, or `text` in the title or body. Pass `date_to` (the `created_at` of the oldest "
            f"message seen) to walk past the cap. Results capped at {MAX_MESSAGES_LIST_LIMIT}."
        ),
        operation_id="signals_scout_messages_list",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        canonical_team = self.team.parent_team or self.team
        if not scout_send_message_enabled(canonical_team):
            raise exceptions.NotFound()
        validated = getattr(request, "validated_query_data", {}) or {}
        may_read_reports = _may_read_reports(request, self, canonical_team)
        text = validated.get("text") or None
        if text and not may_read_reports:
            raise exceptions.PermissionDenied(
                "Searching message text needs read access to inbox reports. Remove `text`, or use a credential "
                "that can read inbox reports."
            )
        rows = list_messages(
            team_id=canonical_team.id,
            skill_name=validated.get("skill_name") or None,
            route=validated.get("route") or None,
            status=validated.get("status") or None,
            run_id=validated.get("run_id"),
            report_id=validated.get("report_id"),
            date_from=validated.get("date_from"),
            date_to=validated.get("date_to"),
            text=text,
            limit=validated.get("limit") or DEFAULT_MESSAGES_LIST_LIMIT,
        )
        context = {"may_read_reports": may_read_reports}
        return Response(ScoutMessageSerializer(rows, many=True, context=context).data)


def _eligibility_run_id(request: Request, *, team_id: int, supplied: uuid.UUID | None) -> str | None:
    """The run whose scout-level write gate `emit_eligibility` must answer for, or None for no scout.

    Provenance first. A scout sandbox's OAuth token is bound to the task that dispatched its run and
    the sandbox cannot choose that binding, so it names the calling scout even when the agent passes
    nothing, which is what makes the returned eligibility the calling scout's own rather than
    whatever it remembered to ask about. A supplied `run_id` is only a hint, used when there is no
    binding (a person inspecting one scout's posture), and it is verified against this team, so it
    can neither reach another project's config nor let a sandbox read a different scout's gate.
    """
    bound = run_id_for_sandbox_task(task_id=_sandbox_bound_task_id(request), team_id=team_id)
    if bound is not None:
        return bound
    return str(supplied) if supplied is not None else None


def _overlay_effective_emit_eligibility(body: dict[str, Any], *, team_id: int, run_id: str | None) -> None:
    """Replace the stored team-wide `emit_eligibility` with the calling scout's effective one.

    Updates both response sections, and no-ops when no scout run resolves or the payload predates the
    section. The profile row is shared per team, so what it stores can only be the team-wide floor;
    the scout reading it also has its own config's dry-run toggle to clear. Re-deriving here rather
    than at build time keeps that answer live too, because the row is cached for up to
    `PROFILE_TTL` while the gate is re-read from the config on every write.
    """
    effective = emit_eligibility_for_run(team_id=team_id, run_id=run_id)
    if effective is None:
        return
    inventory = body["payload"].get("inventory")
    if isinstance(inventory, dict) and "emit_eligibility" in inventory:
        inventory["emit_eligibility"] = effective
        body["summary"]["emit_eligibility"] = effective


class SignalProjectProfileViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Project profile — deterministic snapshot of \"what's true about this project\".

    Singleton per team — there's no list, retrieve, or write surface. The agent calls
    `current` right after reading its skill to orient on this team's product mix,
    integrations, signal coverage, and existing inbox surface in one tool call instead of
    burning 4-5 discovery calls. Lazy-recomputes on cache miss / TTL expiry / source-version
    bump; the response is always either the latest cached profile or a freshly-built one.

    The response leads with the compact `summary` envelope and trails with `payload`, because
    the inventory is large enough that a client can truncate the result before the emit gate
    the scout has to read. `summary_only=true` drops `payload` for a caller that wants the
    gate alone.

    Exposed as a `@action(detail=False, url_path="current")` rather than `list()` so the
    OpenAPI spec — and every generated client downstream of it (`api.ts`, MCP tool
    response shape, etc.) — types the response as a single `ProjectProfileApi` instead
    of `ProjectProfileApi[]`. drf-spectacular and Orval treat the bare `list` action as
    a paginated collection by URL convention even when `responses=ProjectProfileSerializer`
    is set; routing through a named action breaks that convention without changing the
    semantics.
    """

    serializer_class = ProjectProfileSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # `.unscoped()` — see `SignalScoutRunViewSet` for the same module-load reasoning.
    # The `current` action filters by team_id explicitly via `get_project_profile`.
    queryset = SignalProjectProfile.objects.unscoped()
    pagination_class = None

    # The DRF default `list` operation_id would be `signals_scout_project_profile_list`,
    # which renders as `scout-project-profile-list` in the MCP. The agent-facing
    # tool is semantically a "get the current profile" (singleton), not a "list" — override
    # the id so it matches the tool name in tools.yaml and the scout's bootstrap step.
    @validated_request(
        operation_id="signals_scout_project_profile_get",
        query_serializer=ProjectProfileQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ProjectProfileSerializer,
                description=(
                    "The team's current project profile: freshly built for the internal scout token, or the "
                    "newest stored profile for other callers, with `stale=true` when it is past `expires_at`."
                ),
            ),
            404: OpenApiResponse(
                description=(
                    "The team has no project profile yet, and the caller is not the internal scout token "
                    "(which builds on cache miss). A background build starts, so retry in a minute."
                ),
            ),
        },
        summary="Get the current project profile",
        description=(
            "Return the team's deterministic project profile. The response opens with a compact `summary` "
            "envelope carrying the emit gate and the inbox report counts, then the full `payload`. The "
            "inventory runs to tens of kilobytes, so a client that truncates a long tool result still keeps "
            "the gate. Pass `summary_only=true` to omit `payload` entirely. For the internal scout token the "
            "response reflects the newest non-expired cached row or a freshly-built one (lazy compute on cache "
            "miss); `force_refresh=true` skips the cache and rebuilds from authoritative sources. Public read "
            "callers (session auth or a `signal_scout:read` PAK) get the newest stored profile whatever its age, "
            "with `stale=true` when it is past `expires_at`. They never build inline: when the team has no "
            "profile, the call starts a background build and returns 404, so retry in a minute. Read this at "
            "the start of a run to orient on the team's product mix, integrations, warehouse sources, signal "
            "coverage, and existing inbox surface."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="current",
        url_name="current",
        pagination_class=None,
        # Without explicit `required_scopes`, `APIScopePermission` falls into the
        # "no scopes declared" branch in `posthog/permissions.py:490` and rejects
        # the request — the rejection message even reads "does not support
        # personal API key access" regardless of whether the request was
        # authenticated via PAK or OAuth, because that branch fires for both.
        # `signal_scout:read` is the public, user-grantable read scope already
        # used by `runs-list`, `runs-retrieve`, and `memory-list` on this surface.
        required_scopes=["signal_scout:read"],
    )
    def current(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        caller_is_internal_scout = _caller_carries_scout_internal_scope(request)
        # Both `force_refresh` and the lazy build-on-miss run the full inventory rebuild
        # (per-section table scans + the ClickHouse top-events aggregation) and write a row,
        # so both are gated to the internal scout token. A session-authenticated GET bypasses
        # CSRF (safe method), so letting it build would make the rebuild CSRF-triggerable; a
        # `signal_scout:read` PAK could likewise spam recomputes. Untrusted read callers get
        # the newest stored profile of any age. When the team has none, they queue one deduped
        # background build per team, which bounds what a forged GET can cost.
        force_refresh = bool(validated.get("force_refresh", False)) and caller_is_internal_scout
        team_id = _canonical_team_id(self)
        profile = get_project_profile(
            team_id=team_id,
            force_refresh=force_refresh,
            lazy_build=caller_is_internal_scout,
        )
        if profile is None:
            enqueue_project_profile_build(team_id)
            raise exceptions.NotFound(
                "No project profile has been built for this team yet. A build has started, so retry in a minute."
            )
        body = profile.as_dict()
        _overlay_effective_emit_eligibility(
            body,
            team_id=team_id,
            run_id=_eligibility_run_id(request, team_id=team_id, supplied=validated.get("run_id")),
        )
        if validated.get("summary_only", False):
            # `payload` is `required=False` on the serializer, so dropping the key here omits it
            # from the response rather than rendering it null.
            body.pop("payload", None)
        return Response(ProjectProfileSerializer(body).data)


class SignalScoutMetadataViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Team-scoped scout metadata: enrollment, the alpha banner, and the enforced run limits.

    All resolved from the `signals-scout` flag payload — the same read and three-layer cap
    resolution the coordinator applies at dispatch — so the UI shows the *enforced* throttle, not
    what a user assumes they set. Read-only and side-effect free.

    Exposed via a `current` action rather than `list` for the same reason as
    `SignalProjectProfileViewSet`: a bare `list` action types the response as a paginated
    collection downstream (drf-spectacular / Orval), and this is a singleton.
    """

    serializer_class = ScoutMetadataSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    # No model backs this endpoint — metadata is computed from the flag payload. A real queryset is
    # still required to satisfy the team/org viewset mixin; the `current` action never reads it.
    queryset = SignalScoutConfig.objects.unscoped()
    pagination_class = None

    @extend_schema(
        responses={
            200: OpenApiResponse(
                response=ScoutMetadataSerializer,
                description="This project's scout enrollment, announcement banner, and enforced run limits.",
            ),
        },
        summary="Get scout metadata",
        description=(
            "Return the project's scout metadata: whether it is enrolled, the current announcement "
            "banner (e.g. an alpha run-limit notice, or null when unset), and the enforced run "
            "limits with current usage. Limits reflect what the coordinator actually applies at "
            "dispatch, so a user can see the real throttle rather than what they assume they set. "
            "All values come from the `signals-scout` flag payload, so the banner and caps can "
            "change with no deploy."
        ),
        operation_id="signals_scout_metadata_get",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="current",
        url_name="current",
        pagination_class=None,
        # `signal_scout:read` is the public, user-grantable read scope used across this surface;
        # without explicit `required_scopes` APIScopePermission rejects the request outright.
        required_scopes=["signal_scout:read"],
    )
    def current(self, request: Request, *args, **kwargs) -> Response:
        metadata = resolve_team_metadata(_canonical_team_id(self))
        return Response(ScoutMetadataSerializer(metadata.as_dict()).data)


# A team filter that finds nothing has two very different causes, and a scout that reads both as
# "no such team" stops routing to a team that exists. The roster endpoint is off by default at the
# GitHub source, so an absent slug is much more often unsynced coverage than a wrong name.
MEMBERSHIP_NOT_SYNCED = (
    "This project has no synced team roster, so a team slug can't be resolved to people. Turn on the "
    "`teams` and `team_members` schemas for the GitHub data warehouse source (they need the "
    "organization Members permission), or match the owner by name or email instead."
)
TEAM_NOT_IN_ROSTER = (
    "The synced team roster holds no members for '{team}'. Teams sync one by one, so this usually means "
    "'{team}' isn't synced here rather than that it doesn't exist. Match the owner by name or email "
    "instead, and don't report the team as missing."
)


class _TeamRosterUnavailable(exceptions.APIException):
    """503 for a team roster the warehouse could not answer for. The project may well sync it, so
    this must not read as the "turn the sync on" message above, which would send a scout to change
    a setting that is already right."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "team_roster_unavailable"
    default_detail = (
        "Couldn't read this project's team roster, so a team slug can't be resolved right now. Try the "
        "call again. If it keeps failing, match the owner by name or email instead."
    )


class SignalScoutMembersViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Project member roster for reviewer routing — sandbox-only.

    `scope_object = "signal_scout_internal"` makes this a strictly scout-run-only surface: the object is
    in `INTERNAL_API_SCOPE_OBJECTS`, so session auth, personal API keys, and the `*` consent wildcard are
    all rejected (`posthog/permissions.py`), and only a harness sandbox OAuth token — which carries
    `signal_scout_internal:write`, satisfying the default `list` action's `signal_scout_internal:read`
    requirement (write implies read) — can reach it. The roster is member PII (emails, names, GitHub
    logins), and this gate keeps it off every user-grantable credential and out of a customer's public MCP
    catalog — the same internal-vs-external boundary as `emit-signal`, the other internal-scope scout tool.
    The narrower `signal_scout_report` scope (report-channel scouts only) would tighten this to the tool's
    sole consumer, but that scope is transient — a temporary split kept only while emit-signal and
    emit-report coexist — so a durable tool stays on `signal_scout_internal` rather than coupling to a scope
    slated for removal. The residual exposure (a baseline scout reading its own team's roster) is bounded to
    the single-team sandbox token.

    The roster is resolved server-side (a plain ORM read via `Team.all_users_with_access()`, not a DRF
    request through the OAuth permission layer), which is why the org-nested `org-members-list` tool —
    stripped from a scoped-team token's catalog and 403'd by the org-nested permission gate — can't serve
    this and a project-nested tool can. Scoping through `all_users_with_access()` (not the whole org) keeps
    a scout on a private project from enumerating members who lack access to it.
    """

    serializer_class = ScoutMemberSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout_internal"
    # No team-scoped model backs this endpoint — members are resolved from project access. A queryset is
    # still required to satisfy the team/org viewset mixin; `list` never reads it. Mirrors
    # `SignalScoutMetadataViewSet`.
    queryset = SignalScoutConfig.objects.unscoped()
    pagination_class = None

    @validated_request(
        query_serializer=ScoutMembersQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutMemberSerializer(many=True),
                description="The project's members, each with their routing identity.",
            ),
        },
        summary="List project members for reviewer routing",
        description=(
            "Return the people who can review work on this project — one row per member with access to it, "
            "each with their `user_uuid`, `email`, `first_name`/`last_name`, resolved GitHub `login` (null "
            "when they have no linked GitHub identity), and the `teams` they're on. The cold-start "
            "reviewer-routing path: when a finding's owner can't be read off a fetched entity's `created_by` "
            "and there's no cached `reviewer:<area>` memory or inbox precedent, list members, match the owner "
            "by email/name, then put their resolved `github_login` in `suggested_reviewers` on `emit-report` / "
            "`edit-report`. Pass `team` to resolve a team slug to the people on it, maintainers first. Pass "
            f"`search` to narrow a large roster; the result is capped at {MAX_PROJECT_MEMBERS}. When `search` or "
            f"`team` narrows the result to {MAX_MEMBERS_WITH_ACTIVITY} members or fewer, each row also carries "
            "`activity`: the member's recent work, so you can check they are close to the affected area. "
            "Strictly team-scoped."
        ),
        operation_id="signals_scout_members_list",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        canonical_team = self.team.parent_team or self.team
        team_slug = (validated.get("team") or "").strip().lstrip("@").rsplit("/", 1)[-1].lower() or None
        roster = list_project_members(canonical_team, search=validated.get("search") or None, team_slug=team_slug)
        if team_slug is not None and roster.membership_read_failed:
            raise _TeamRosterUnavailable
        if team_slug is not None and not roster.membership_synced:
            raise exceptions.ValidationError({"detail": MEMBERSHIP_NOT_SYNCED})
        if team_slug is not None and not roster.team_is_covered:
            raise exceptions.ValidationError({"detail": TEAM_NOT_IN_ROSTER.format(team=team_slug)})
        rows = [dataclasses.asdict(member) for member in roster.members]
        if (validated.get("search") or team_slug) and len(rows) <= MAX_MEMBERS_WITH_ACTIVITY:
            activities = _member_activities(canonical_team, [row["user_uuid"] for row in rows])
            for row in rows:
                activity = activities.get(row["user_uuid"])
                row["activity"] = dataclasses.asdict(activity) if activity is not None else None
        return Response(ScoutMemberSerializer(rows, many=True).data)


class SignalScoutReportDiscussionsViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Discussions people opened on the calling scout's reports — sandbox-only.

    `signal_scout_internal` keeps this off every user-grantable credential, like
    `SignalScoutMembersViewSet`. The scout is never a parameter: it is the skill of the run the
    sandbox token is bound to, so a run reads discussions on its own scout's reports and no other.
    A token bound to no scout run (a report-pipeline stage) is refused. A private trial run reads
    nothing, because its reports live in trial state rather than on the live fleet's rows, and so
    does a run whose credential fails the reports read gate (`_may_read_reports`).
    See `report_discussions.py` for the scope and visibility rules.
    """

    serializer_class = ScoutReportDiscussionSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout_internal"
    # No row of this model is read; the mixin needs a queryset. Mirrors `SignalScoutMembersViewSet`.
    queryset = SignalScoutConfig.objects.unscoped()
    pagination_class = None

    @validated_request(
        query_serializer=ScoutReportDiscussionsQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutReportDiscussionSerializer(many=True),
                description="Discussions on reports the calling scout emitted or edited, newest first.",
            ),
            403: OpenApiResponse(description="The caller is not a scout run."),
        },
        summary="List discussions on your scout's reports",
        description=(
            "Return the discussions people opened with Ask AI or in a report's Slack thread on inbox reports your "
            "scout emitted or edited, newest first, each with the latest summary of the conversation and its "
            "outcome. Callable only from a scout run, which is read from the run's credential."
        ),
        operation_id="signals_scout_report_discussions_list",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        validated = getattr(request, "validated_query_data", {}) or {}
        canonical_team = self.team.parent_team or self.team
        run_id = run_id_for_sandbox_task(task_id=_sandbox_bound_task_id(request), team_id=canonical_team.id)
        if run_id is None:
            raise exceptions.PermissionDenied("Only a scout run can list discussions on its reports.")
        if trial_run_for_request(request, canonical_team.id) is not None:
            return Response([])
        # Rows quote report titles and discussion outcomes, which the notes list withholds from a
        # caller failing the same reports read gate.
        if not _may_read_reports(request, self, canonical_team):
            return Response([])
        skill_name = (
            SignalScoutRun.objects.for_team(canonical_team.id).values_list("skill_name", flat=True).get(id=run_id)
        )
        report_id = validated.get("report_id")
        discussions = list_report_discussions(
            team=canonical_team,
            skill_name=skill_name,
            report_id=str(report_id) if report_id is not None else None,
            since=validated.get("since"),
            limit=validated["limit"],
        )
        return Response(
            ScoutReportDiscussionSerializer([dataclasses.asdict(row) for row in discussions], many=True).data
        )


def _member_activities(team: Team, user_uuids: list[str]) -> dict[str, MemberActivity]:
    """Best effort: the roster is the routing source, so a failed activity read leaves every row without one."""
    if not user_uuids:
        return {}
    try:
        return member_activities(team, user_uuids) or {}
    except Exception:
        logger.exception("scout_members_activity_read_failed", team_id=team.id)
        return {}


def _reject_if_enabled_cap_reached(team_id: int, skill_name: str, *, cap: int) -> None:
    """Raise when enabling this scout would push the team past the per-team enabled cap.

    Counts every enabled config except this skill's own row, so re-asserting
    `enabled=True` on an already-enabled scout is always allowed. `cap` is the project's
    effective ceiling, so the number in the error is the number enforcement uses; the
    caller resolves it before opening its transaction, since resolving it reads the flag
    and every write path here holds a row lock. The error names the count apart from the
    cap, because a lowered cap pauses nothing and can leave the count above it.
    Best-effort (count + write, no lock): a concurrent enable can overshoot by one, which
    the coordinator's per-tick caps still bound.
    """
    enabled = enabled_scout_count(team_id, exclude_skill=skill_name)
    if enabled >= cap:
        to_disable = enabled - cap + 1
        raise exceptions.ValidationError(
            {
                "enabled": (
                    f"This project already has {enabled} enabled scouts, and its limit is {cap}. "
                    f"Disable {to_disable} {'scout' if to_disable == 1 else 'scouts'} before you enable another."
                )
            }
        )


def _upsert_scout_config(
    *,
    team_id: int,
    skill_name: str,
    tunables: dict,
    request: Request,
    serializer_context: dict,
    max_enabled_scouts: int,
) -> tuple[SignalScoutConfig, bool]:
    """Create or tune one config while preserving the existing config endpoint's upsert semantics."""

    # The per-team cap only gates net-new enables: creating an enabled row or
    # flipping a disabled row on. Reasserting an already-enabled scout stays exempt.
    existing = SignalScoutConfig.objects.for_team(team_id).select_for_update().filter(skill_name=skill_name).first()
    team = Team.objects.get(id=team_id)
    defaults = _resolve_scout_config_grants(
        request=request,
        team=team,
        skill_name=skill_name,
        config=existing,
        data=tunables,
    )
    will_enable = (
        tunables.get("enabled", True)
        if existing is None
        else (not existing.enabled and tunables.get("enabled") is True)
    )
    if will_enable:
        _reject_if_enabled_cap_reached(team_id, skill_name, cap=max_enabled_scouts)

    # `team_id` stays in the kwargs because queryset filters do not propagate into
    # the row Django builds for `get_or_create`.
    config, created = SignalScoutConfig.objects.for_team(team_id).get_or_create(
        team_id=team_id,
        skill_name=skill_name,
        defaults={
            **defaults,
            "created_by": cast(User, request.user),
            "enabled_by": cast(User, request.user) if tunables.get("enabled", True) else None,
        },
    )
    if created or not tunables:
        return config, created

    update_data = tunables
    request_data = getattr(request, "data", {})
    if isinstance(request_data, Mapping):
        nested_config = request_data.get("config")
        raw_config = nested_config if isinstance(nested_config, Mapping) else request_data
        raw_destinations = raw_config.get("output_destinations")
        raw_slack = raw_destinations.get("slack") if isinstance(raw_destinations, Mapping) else None
        thread_reports_was_supplied = isinstance(raw_slack, Mapping) and "thread_reports" in raw_slack

        incoming_destinations = tunables.get("output_destinations")
        incoming_slack = incoming_destinations.get("slack") if isinstance(incoming_destinations, dict) else None
        current_slack = config.output_destinations.get("slack") if config.output_destinations else None
        if (
            not thread_reports_was_supplied
            and isinstance(incoming_destinations, dict)
            and isinstance(incoming_slack, dict)
            and isinstance(current_slack, dict)
            and current_slack.get("thread_reports") is False
        ):
            update_data = {
                **tunables,
                "output_destinations": {
                    **incoming_destinations,
                    "slack": {**incoming_slack, "thread_reports": False},
                },
            }

    config = SignalScoutConfig.objects.for_team(team_id).select_for_update().get(id=config.id)
    # The coordinator or another caller may have won the create race. Apply only
    # fields supplied by this request so omitted settings remain untouched.
    update = SignalScoutConfigUpdateSerializer(
        config,
        data=update_data,
        partial=True,
        context=serializer_context,
    )
    update.is_valid(raise_exception=True)
    update.validated_data.update(
        _resolve_scout_config_grants(
            request=request,
            team=team,
            skill_name=skill_name,
            config=config,
            data=update.validated_data,
        )
    )
    save_kwargs: dict[str, Any] = {}
    # An explicit enable also claims a row the inbox seed switched on, so it reads as chosen. Not on a
    # locked row: `enabled_by` decides who holds the lock, and a no-op enable never passes the lock gate.
    if update.validated_data.get("enabled") and (
        not config.enabled or (config.enabled_by_id is None and not config.lifecycle_locked)
    ):
        save_kwargs["enabled_by"] = request.user
    # Provenance is create-only, so the update serializer does not carry it. Stamp it here for the
    # row someone else created first, or the owning product would never find its own scout.
    for field in ("source_product", "source_id"):
        if tunables.get(field) and not getattr(config, field):
            save_kwargs[field] = tunables[field]
    return update.save(**save_kwargs), False


@frozen
class ScoutCreationOutcome:
    """What a scout creation produced. `created` is False when a scout of this name already existed
    and the supplied config was applied to it instead."""

    skill: LLMSkill
    config: SignalScoutConfig
    created: bool


def create_scout_for_source(
    *,
    team: Team,
    user: User,
    name: str,
    display_name: str = "",
    description: str,
    body: str,
    files: list[Any],
    config_options: dict[str, Any],
    request: Any,
    serializer_context: dict[str, Any],
    source_product: str | None = None,
    source_id: str | None = None,
) -> ScoutCreationOutcome:
    """Create a scout skill and its config in one transaction, optionally recording who owns it.

    `source_product` / `source_id` are trusted arguments, never request input: the caller is another
    product's view that has already checked the caller may act on the object being named. They are
    deliberately absent from the public create serializer, because this endpoint cannot make that
    check for an object it knows nothing about, and a claim it cannot verify must not be storable.

    Creating a scout creates an `LLMSkill` carrying the report-channel agent tools, so the caller
    clears the skill-authoring bar here whatever route they came in by. A product that owns the
    object checks its own access on top; it cannot stand in for this one.

    `name` is the scout's permanent identity; `display_name` is the label, and it is the only one
    of the two a rename ever touches. A caller that has a display name and no identity in mind
    should go through `create_scout_with_generated_slug`, which derives one and handles the
    collision case this function cannot see.
    """
    if not UserAccessControl(user=user, team=team).check_access_level_for_resource("llm_skill", "editor"):
        raise exceptions.PermissionDenied("Creating a scout requires editor access to skills.")

    _assert_scout_tool_selection_access(request=request, team=team, data=config_options)

    max_enabled_scouts = max_enabled_scouts_for_team(team.id)
    enrollment = TrialService(team).enroll_on_activation(
        user=user,
        api_scopes=get_authenticator_scopes(request.successful_authenticator),
        enabled=config_options.get(
            "enabled", not SignalScoutConfig.objects.for_team(team.id).filter(skill_name=name).exists()
        ),
    )
    with transaction.atomic():
        try:
            skill = create_skill(
                team,
                user=user,
                name=name,
                description=description,
                body=body,
                allowed_tools=sorted(REPORT_CHANNEL_TOOLS),
                files=files,
            )
            skill_created = True
        except LLMSkillDuplicateNameConflictError:
            existing_skill = (
                LLMSkill.objects.select_for_update().filter(team=team, name=name, is_latest=True, deleted=False).first()
            )
            if existing_skill is None:
                raise
            if not _skill_matches_scout_definition(
                existing_skill,
                description=description,
                body=body,
                files=files,
            ):
                raise Conflict("A scout with this name already exists with a different definition.")
            skill = existing_skill
            skill_created = False

        with enrollment:
            tunables = dict(config_options)
            if display_name:
                # Only when one was given: the upsert applies every tunable to a row that already
                # exists, and a blank would clear a label the existing scout was renamed to.
                tunables["display_name"] = display_name
            if not skill_created:
                # Reusing a name adopts someone else's scout, and the tunables apply to its config as
                # an edit — so a locked scout keeps its lifecycle gate on this route too. A scout
                # authored in this request has no other owner to protect it from.
                adopted_config = (
                    SignalScoutConfig.objects.for_team(team.id).select_for_update().filter(skill_name=name).first()
                )
                guard_scout_lifecycle_fields(
                    request=request,
                    team=team,
                    skill_name=name,
                    config=adopted_config,
                    requested=tunables,
                    action="create_scout",
                )
            if source_product and source_id:
                # Reusing a name adopts the existing config, and the source pair is what the owning
                # product's report route trusts — so adopting an unowned scout would expose everything it
                # filed before. A scout belongs to one object for its whole life, or to none.
                existing_config = SignalScoutConfig.objects.for_team(team.id).filter(skill_name=name).first()
                if existing_config is not None and (existing_config.source_product, existing_config.source_id) != (
                    source_product,
                    source_id,
                ):
                    raise Conflict("A scout with this name already exists and belongs elsewhere. Pick another name.")
                tunables["source_product"] = source_product
                tunables["source_id"] = source_id
            config, config_created = _upsert_scout_config(
                team_id=team.id,
                skill_name=name,
                tunables=tunables,
                request=request,
                max_enabled_scouts=max_enabled_scouts,
                serializer_context=serializer_context,
            )
            # `create_skill` derives the server-owned `category` from the name prefix, so a scout under
            # any other name lands uncategorized: off the skills UI's Scouts tab, and refused by the
            # duplicate-name branch above, which reads the category as proof that the stored skill is a
            # scout. Stamp after the config row exists, since that row is what makes it one. The
            # queryset update leaves the in-memory row stale, so mirror it onto the returned instance.
            ensure_scout_category(team.id, skill_name=name)
            skill.category = SCOUT_SKILL_CATEGORY

    return ScoutCreationOutcome(skill=skill, config=config, created=skill_created or config_created)


def create_scout_with_generated_slug(
    *,
    team: Team,
    user: User,
    display_name: str,
    **kwargs: Any,
) -> ScoutCreationOutcome:
    """Create a scout under a slug derived from `display_name`, retrying when the slug is taken.

    `allocate_scout_slug` picks a free slug by reading the names already in use, so a create that
    lands between that read and the insert takes the chosen slug out from under this one. The loop
    is what makes two concurrent creates of "Checkout failures" resolve to `checkout-failures` and
    `checkout-failures-2` instead of one of them failing: each attempt re-allocates, holding back
    the slugs it already lost so it cannot pick one of them twice.

    Retrying is only correct for a generated slug, which is why it lives here rather than in
    `create_scout_for_source`: a caller that named the scout itself gets the conflict, because
    quietly storing a different identifier than the one it asked for would be worse. Each attempt
    opens its own transaction, so a failed insert is rolled back before the next one starts.

    One case the loop deliberately does not retry: the request loses the race to a create whose
    definition matches byte for byte, and `create_scout_for_source` adopts that scout and answers
    200 rather than suffixing past it. Only a concurrent double-submit reaches that — a later
    repeat never does, because allocation has already moved on to the next free suffix — and
    sharing one scout beats leaving a duplicate behind a request the client sent twice.

    So a generated name is not the idempotent route an explicit `name` is: repeating the same
    display name and body makes a second scout. That follows from generating the identity, since
    nothing in a repeated request says which earlier scout it meant.
    """
    lost: set[str] = set()
    for attempt in range(SLUG_ALLOCATION_ATTEMPTS):
        name = allocate_scout_slug(team_id=team.id, display_name=display_name, taken=lost)
        try:
            return create_scout_for_source(team=team, user=user, name=name, display_name=display_name, **kwargs)
        except (Conflict, LLMSkillDuplicateNameConflictError):
            if attempt == SLUG_ALLOCATION_ATTEMPTS - 1:
                raise
            lost.add(name)
    raise AssertionError("unreachable: the last attempt either returns or re-raises")


def _skill_matches_scout_definition(
    skill: LLMSkill,
    *,
    description: str,
    body: str,
    files: list[dict[str, str]],
) -> bool:
    stored_files = list(
        LLMSkillFile.objects.filter(skill=skill).order_by("path").values_list("path", "content", "content_type")
    )
    requested_files = sorted((file["path"], file["content"], file.get("content_type", "text/plain")) for file in files)
    return (
        skill.description == description
        and skill.body == body
        and skill.category == "scout"
        and skill.license == ""
        and skill.compatibility == ""
        # A source product's template record is server-owned, so a retried create still matches.
        and {k: v for k, v in (skill.metadata or {}).items() if k not in SOURCE_TEMPLATE_METADATA_KEYS} == {}
        and set(skill.allowed_tools or []) == REPORT_CHANNEL_TOOLS
        and stored_files == requested_files
    )


@dataclass(frozen=True)
class _ScoutSkillInfo:
    """Per-skill metadata the config serializer needs but doesn't store on the config row.

    Every field comes from the team's latest `LLMSkill` row for the scout (plus, for `role`, the
    canonical fleet on disk), resolved by the view in one query so the list endpoint stays a
    single lookup rather than one per config.
    """

    description: str
    origin: str  # "canonical" | "custom" — see `lazy_seed.scout_skill_origin`.
    role: str  # "specialist" | "operational" — see `lazy_seed.is_operational_scout`.
    # The retirement PostHog announced for this scout, as the sync stored it on the row, plus the
    # phase computed against now. None when the scout is not being retired.
    deprecation: dict | None


def _skill_info_for(team_id: int, skill_names: list[str]) -> dict[str, _ScoutSkillInfo]:
    """Map each scout `skill_name` to its latest `LLMSkill` description, origin and role on the team.

    One query for the whole config list — feeds the serializer's `description`, `scout_origin` and
    `scout_role` fields so callers get a quick steer on each scout (and on whether the roster may
    offer to delete it) without loading the full skill body. Archived skills retain their origin
    and role so archival cannot bypass deletion protection. Their descriptions stay empty.
    """
    names = list(set(skill_names))
    if not names:
        return {}
    rows = LLMSkill.objects.filter(team_id=team_id, name__in=names, is_latest=True).values_list(
        "name", "description", "metadata", "deleted"
    )
    now = timezone.now()
    return {
        name: _ScoutSkillInfo(
            description="" if deleted else (description or ""),
            origin=(origin := scout_skill_origin(name, metadata)),
            # The role is only the harness's to claim on a scout the harness owns: a team's own
            # skill sharing a canonical name is custom, and reads as a specialist like any other.
            role=SCOUT_ROLE_OPERATIONAL
            if origin == ScoutOrigin.CANONICAL.value and is_operational_scout(name)
            else SCOUT_ROLE_SPECIALIST,
            deprecation=_deprecation_for_row(metadata, now),
        )
        for name, description, metadata, deleted in rows
    }


def _deprecation_for_row(metadata: dict | None, now: datetime) -> dict | None:
    """The stored retirement marker plus the phase it is in, or None when there is none.

    The phase is computed here rather than stored, because it turns over on a date with nothing
    running: a row written while the retirement was announced would otherwise still read
    `announced` after its sunset, and the chip would say a scout is retiring that already stopped.
    A marker with no sunset reads `retired`, matching the reconcile that retires it on its next
    pass, so a person is never shown a retirement date that does not exist.
    """
    stored = deprecation_metadata_of(metadata)
    if stored is None:
        return None
    raw_sunset = stored.get("sunset_at")
    sunset_at = parse_datetime(raw_sunset) if isinstance(raw_sunset, str) else None
    phase = "announced" if sunset_at is not None and sunset_at > now else "retired"
    return {
        "phase": phase,
        "reason": stored.get("reason") or "",
        "superseded_by": stored.get("superseded_by") or "",
        "sunset_at": sunset_at,
    }


def _precheck_scout_repositories(request: Request, *, team: Team, config_id: uuid.UUID) -> bool:
    """Run the GitHub reachability check for a `repositories` PATCH before the row lock.

    The check may refresh the repository cache over the network, and the PATCH below holds the
    config row under `select_for_update` while its serializer validates, so run here it never
    holds the row for GitHub's latency. Returns whether it ran; the serializer then skips it.
    Malformed input is left to the serializer, which rejects it before it could reach GitHub.
    """
    requested = request.data.get("repositories")
    if not isinstance(requested, list) or not all(isinstance(repository, str) for repository in requested):
        return False
    current = (
        SignalScoutConfig.objects.unscoped()
        .filter(team_id=team.id, id=config_id)
        .values_list("repositories", flat=True)
        .first()
    )
    try:
        validate_scout_repositories(requested, {"team": team}, current=current)
    except exceptions.ValidationError as error:
        raise exceptions.ValidationError({"repositories": error.detail}) from error
    return True


def _canonical_team(view: TeamAndOrgViewSetMixin) -> Team:
    """The team scout rows belong to — see `_canonical_team_id` for why a child environment
    resolves to its parent. Costs a query only on a child-environment request."""
    team_id = _canonical_team_id(view)
    return view.team if view.team.id == team_id else Team.objects.get(id=team_id)


def _stored_write_scopes(raw: object) -> list[str]:
    """The stored grant as the gate should compare against: a list of strings, or nothing.

    Reads the column the way the mint path does. A hand-edited object such as
    `{"dashboard:write": false}` grants nothing at mint time, and iterating it here would turn
    its keys into a grant the gate then treats as already held.
    """
    if not isinstance(raw, list):
        return []
    return [scope for scope in raw if isinstance(scope, str)]


def assert_can_grant_scout_write_scopes(
    *,
    request: Request,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig | None,
    added_scopes: set[str],
) -> None:
    """Gate on changing what one scout may write in the project.

    Write access is the config field that decides what an unattended agent can change, and the run
    holds it as the scout's resolved acting user rather than as the person editing the config. So it
    asks for a stronger claim on the scout than tuning its schedule does: the person the runs act
    as, or a project admin. The acting user comes from `resolve_scout_acting_user_id`, which only
    reads identity sources the person set themselves (the author of the latest version, then who
    enabled or created the config). `LLMSkillOwner` is deliberately not consulted: any skill editor
    can rewrite the owner list, so it would let an editor appoint themselves and pass this gate.

    A scoped credential must also carry each scope it adds. A personal API key or OAuth token minted
    with only `signal_scout:write` is a deliberate narrowing, and letting it configure a run that
    mints `dashboard:write` would widen that credential through the next run. Session callers carry
    no API scopes and skip that leg.

    Every other config field keeps the plain `signal_scout:write` bar.
    """
    _assert_token_carries_scopes(request, added_scopes)
    _assert_scout_author_or_admin(
        request=request,
        team=team,
        skill_name=skill_name,
        config=config,
        denial="Only the person who authored this scout or a project admin can change its write access.",
    )


def _assert_scout_author_or_admin(
    *,
    request: Request,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig | None,
    denial: str,
) -> None:
    user = cast(User, request.user)
    level = UserPermissions(user=user, team=team).current_team.effective_membership_level
    if level is not None and level >= OrganizationMembership.Level.ADMIN:
        return
    if resolve_scout_acting_user_id(team, skill_name, config) == user.pk:
        return
    raise exceptions.PermissionDenied(denial)


def has_skill_editor_access(user: User, team: Team) -> bool:
    return UserAccessControl(user=user, team=team.parent_team or team).check_access_level_for_resource(
        "llm_skill", "editor"
    )


def assert_custom_image_usable(*, image_id: uuid.UUID, team_id: int, user_id: int, field: str) -> None:
    image = tasks_facade.get_sandbox_custom_image(image_id, team_id, user_id)
    if image is None or image.private:
        raise exceptions.ValidationError(
            {field: "Choose a custom image that exists in this project and is shared with the project."}
        )


def _assert_token_carries_scopes(request: Request, added_scopes: set[str]) -> None:
    token_scopes = get_authenticator_scopes(request.successful_authenticator)
    if token_scopes is not None and "*" not in token_scopes:
        missing = scopes_missing_after_legacy_fallback(request, None, token_scopes, sorted(added_scopes))
        if missing:
            raise InsufficientScope(
                missing,
                detail=f"This API key does not carry {', '.join(missing)}, so it cannot grant that access to a scout.",
            )


def _assert_scout_tool_selection_access(*, request: Request, team: Team, data: Mapping[str, Any]) -> None:
    if "allowed_mcp_tools" not in data and "tool_preset" not in data:
        return
    if _sandbox_bound_task_id(request) is not None:
        raise exceptions.PermissionDenied("Sandbox tokens cannot change a scout's tool selection.")
    if not scout_tool_access_enabled(team):
        raise exceptions.ValidationError({"allowed_mcp_tools": "Scout tool access is not enabled for this project."})


def _resolve_scout_config_grants(
    *,
    request: Request,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig | None,
    data: dict[str, Any],
) -> dict[str, Any]:
    # A new config starts with the default grant, so a create that keeps or narrows it adds nothing.
    current_scopes = set(_stored_write_scopes(config.write_scopes)) if config else set(SCOUT_DEFAULT_WRITE_SCOPES)
    current_tools = config.allowed_mcp_tools if config else None
    selects_tools = "allowed_mcp_tools" in data or "tool_preset" in data
    resolved = dict(data)
    if selects_tools:
        if "tool_preset" in data:
            preset = next(
                preset for preset in get_scout_tool_catalogue().tool_presets if preset.name == data["tool_preset"]
            )
            resolved["allowed_mcp_tools"] = list(preset.tools)
        else:
            resolved["tool_preset"] = "custom" if data["allowed_mcp_tools"] is not None else None

    selected_tools = resolved.get("allowed_mcp_tools", current_tools)
    # A whole-config resend echoes the saved scopes back; only a change contradicts the tool list.
    resends_saved_scopes = not selects_tools and set(data.get("write_scopes", [])) == current_scopes
    if (
        "write_scopes" in data
        and (current_tools is not None or selected_tools is not None)
        and not resends_saved_scopes
    ):
        raise exceptions.ValidationError(
            {"write_scopes": "Write access comes from the tool list. Edit allowed_mcp_tools instead."}
        )

    if selects_tools and selected_tools is not None:
        write_tools = {
            entry.definition.name: entry.definition
            for entry in get_scout_tool_catalogue().tools
            if not entry.definition.read_only
        }
        derived = {
            scope for name in selected_tools if name in write_tools for scope in write_tools[name].required_scopes
        } & SCOUT_GRANTABLE_WRITE_SCOPES
        resolved["write_scopes"] = sorted(derived)
        # Null already permits every tool within the existing scopes; narrowing it adds no tool grant.
        added_tools = set(selected_tools) - set(current_tools) if current_tools is not None else set()
        added_write_tools = added_tools & write_tools.keys()
        required = {scope for name in added_write_tools for scope in write_tools[name].required_scopes}
        if added_write_tools or derived - current_scopes:
            assert_can_grant_scout_write_scopes(
                request=request,
                team=team,
                skill_name=skill_name,
                config=config,
                added_scopes=required | (derived - current_scopes),
            )
    elif selects_tools and current_tools is not None:
        # Clearing an explicit list restores every operation allowed by the retained scopes.
        assert_can_grant_scout_write_scopes(
            request=request,
            team=team,
            skill_name=skill_name,
            config=config,
            added_scopes=current_scopes,
        )
    elif "write_scopes" in data and set(data["write_scopes"]) != current_scopes:
        added_scopes = set(data["write_scopes"]) - current_scopes
        # Narrowing an existing grant is still a change to what the author approved. Narrowing the
        # default on a new config changes nobody's approval, so only an addition needs the gate.
        if config is not None or added_scopes:
            assert_can_grant_scout_write_scopes(
                request=request,
                team=team,
                skill_name=skill_name,
                config=config,
                added_scopes=added_scopes,
            )
    current_image_id = config.custom_image_id if config else None
    if "custom_image_id" in data and data["custom_image_id"] != current_image_id:
        if _sandbox_bound_task_id(request) is not None:
            raise exceptions.PermissionDenied("Sandbox tokens cannot change a scout's custom image.")
        _assert_scout_author_or_admin(
            request=request,
            team=team,
            skill_name=skill_name,
            config=config,
            denial="Only the person who authored this scout or a project admin can change its custom image.",
        )
        if data["custom_image_id"] is not None:
            assert_custom_image_usable(
                image_id=data["custom_image_id"],
                team_id=team.id,
                user_id=cast(User, request.user).pk,
                field="custom_image_id",
            )
    _assert_can_change_scout_report_actions(request=request, team=team, skill_name=skill_name, config=config, data=data)
    _assert_can_change_scout_message_cap(request=request, team=team, config=config, data=data)
    _assert_can_change_scout_spend_limit(request=request, team=team, skill_name=skill_name, config=config, data=data)
    return resolved


def _spend_limit_fields_changed(config: SignalScoutConfig | None, data: Mapping[str, Any]) -> list[str]:
    changed: list[str] = []
    for field in ("spend_limit_usd", "spend_limit_window"):
        if field not in data:
            continue
        stored = getattr(config, field) if config else None
        requested = data[field]
        if field == "spend_limit_usd" and requested is not None and stored is not None:
            # The body carries a string or a number and the row a Decimal. An unparseable value
            # counts as a change, so the serializer is the one to reject it.
            try:
                requested = Decimal(str(requested))
            except InvalidOperation:
                pass
        if requested != stored:
            changed.append(field)
    return changed


def _assert_can_change_scout_spend_limit(
    *, request: Request, team: Team, skill_name: str, config: SignalScoutConfig | None, data: Mapping[str, Any]
) -> None:
    """Gate a change to a scout's spend limit. A whole-config resend that echoes the stored values passes.

    A sandbox token is refused, so a scout cannot raise or remove its own limit. On a scout with
    the lifecycle lock, the change needs the lock's owner-or-admin claim: a low limit stops every
    run of the scout, which is the pause the lock protects against. Anyone else who may edit the
    config may set the limit.
    """
    changed = _spend_limit_fields_changed(config, data)
    if not changed:
        return
    if _sandbox_bound_task_id(request) is not None:
        raise exceptions.PermissionDenied("Sandbox tokens cannot change a scout's spend limit.")
    if config is not None and config.lifecycle_locked:
        assert_can_change_scout_lifecycle(
            request=request, team=team, skill_name=skill_name, config=config, action="spend_limit", fields=changed
        )


def _assert_can_change_scout_message_cap(
    *, request: Request, team: Team, config: SignalScoutConfig | None, data: Mapping[str, Any]
) -> None:
    """Gate on changing how many messages a scout may send a day.

    The same bar as setting message routes, since a higher cap lets the scout interrupt people more
    often: the `llm_skill:write` scope and editor access to skills. Only a change is gated, so a whole-config
    resend that echoes the stored value passes. A sandbox token is refused, so a scout cannot raise its own cap.
    """
    if "max_messages_per_day" not in data:
        return
    if data["max_messages_per_day"] == (config.max_messages_per_day if config else None):
        return
    if _sandbox_bound_task_id(request) is not None:
        raise exceptions.PermissionDenied("Sandbox tokens cannot change a scout's message limit.")
    _assert_token_carries_scopes(request, {"llm_skill:write"})
    if not has_skill_editor_access(cast(User, request.user), team):
        raise exceptions.PermissionDenied(
            "Changing a scout's message limit requires editor access to skills, like setting its message routes."
        )


def _assert_can_change_scout_report_actions(
    *, request: Request, team: Team, skill_name: str, config: SignalScoutConfig | None, data: Mapping[str, Any]
) -> None:
    """Gate on changing which report actions a scout may start, or how many a day.

    A started action runs as the scout's acting user with that person's full posture and MCP
    connections, so only that person may widen the grant. A project admin may narrow it, which
    exposes nobody. A sandbox token is refused outright: a scout acts as that same person, so the
    acting-user leg alone would let a scout grant itself actions.
    """
    current_actions = set(stored_report_actions(config.report_actions)) if config else set()
    current_cap = config.max_report_actions_per_day if config else DEFAULT_SCOUT_REPORT_ACTIONS_PER_DAY
    requested_actions = set(data.get("report_actions", current_actions))
    requested_cap = data.get("max_report_actions_per_day", current_cap)
    if requested_actions == current_actions and requested_cap == current_cap:
        return
    if _sandbox_bound_task_id(request) is not None:
        raise exceptions.PermissionDenied("Sandbox tokens cannot change which report actions a scout may start.")
    _assert_token_carries_scopes(request, {"inbox:write", "task:write"})
    user = cast(User, request.user)
    if resolve_scout_acting_user_id(team, skill_name, config) == user.pk:
        return
    widens = bool(requested_actions - current_actions) or requested_cap > current_cap
    level = UserPermissions(user=user, team=team).current_team.effective_membership_level
    if not widens and level is not None and level >= OrganizationMembership.Level.ADMIN:
        return
    raise exceptions.PermissionDenied(
        "Only the person this scout's runs act as can grant it report actions. A project admin can only remove them."
    )


def guard_scout_lifecycle_fields(
    *,
    request: Request,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig | None,
    requested: object,
    action: str,
) -> None:
    """Apply the lock gate to a write body. A no-op unless the body changes a protected field.

    With no config yet, the gate checks the row the write would create. So a lock set at
    registration asks for the same claim as a lock set afterwards.
    """
    target = config or SignalScoutConfig(team_id=team.id, skill_name=skill_name, created_by=cast(User, request.user))
    fields = lock_protected_changes(requested, config=target)
    if not fields:
        return
    assert_can_change_scout_lifecycle(
        request=request, team=team, skill_name=skill_name, config=target, action=action, fields=fields
    )


def assert_can_change_scout_lifecycle(
    *,
    request: Request,
    team: Team,
    skill_name: str,
    config: SignalScoutConfig,
    action: str,
    fields: list[str] | None = None,
) -> None:
    """Gate on pausing, silencing, deleting, or unlocking a scout that opted into the lock.

    The claim it asks for, and why, is documented on `lifecycle_lock`. The lock is off by default
    and guards only human write paths: a system transition keeps its own rules, so the inactivity
    sweep and the failure breaker still pause a locked scout.
    """
    user = cast(User, request.user)
    if user_holds_scout_lifecycle_claim(team=team, skill_name=skill_name, config=config, user=user):
        return
    record_lifecycle_refusal(
        team=team,
        skill_name=skill_name,
        action=action,
        auth_kind=resolve_auth_kind(request.successful_authenticator),
        user_id=user.pk,
        fields=fields,
    )
    if config.lifecycle_locked:
        raise exceptions.PermissionDenied(
            "This scout is locked, so only the person its runs act as or a project admin can "
            "pause, resume, or delete it."
        )
    raise exceptions.PermissionDenied("Only the person this scout's runs act as or a project admin can lock it.")


def scout_config_context(team: Team, skill_names: list[str], request: Request) -> dict[str, Any]:
    """Serializer context for `SignalScoutConfigSerializer`: skill metadata plus skill owners.

    Both maps are keyed on `skill_name` and resolved for the whole set at once, so listing the
    fleet stays a fixed number of queries instead of one per scout. They are built together
    because the serializer reads both, and a caller that passed only one would quietly serialize
    every scout as unowned.
    """
    # Owner identities are member PII. The sandbox token carries `signal_scout:read`, so without
    # this gate a scout run could list the owners of every custom scout on the team through
    # `scout-config-list`. The skill API only hands a sandbox caller the owners of a skill that
    # opted into the report channel (`LLMSkillSerializer.get_owners`); a scout that needs owners
    # reads them there, and this field stays for the human UI.
    may_read_member_identities = not _caller_carries_scout_internal_scope(request)
    owners_by_skill_name: dict[str, list[User]] = (
        resolve_skill_owners_for_names(team, skill_names) if may_read_member_identities else {}
    )
    return {
        "skill_info": _skill_info_for(team.id, skill_names),
        # Gates `status_changed_by` for the same reason: who turned a scout off is member PII, and
        # a sandbox caller holding `signal_scout:read` has no business reading it here.
        "may_read_member_identities": may_read_member_identities,
        # Owners are recorded on the scout's skill (`LLMSkillOwner`, keyed on the same
        # `skill_name`), so they hold across edits to the skill body. `created_by` / `enabled_by`
        # on the config row say who last flipped a switch, which is a different question.
        "owners_by_skill_name": owners_by_skill_name,
    }


class SignalScoutViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Create a runnable custom scout and its config through one atomic API call."""

    serializer_class = SignalScoutCreateSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [
        IsAuthenticated,
        APIScopePermission,
        AccessControlPermission,
        ScoutCanonicalTeamAccessPermission,
    ]
    required_scopes = ["llm_skill:write", "signal_scout:write"]
    scope_object = "llm_skill"
    queryset = LLMSkill.objects.all()
    pagination_class = None

    def _assert_can_create_scout(self, *, user: User, canonical_team: Team) -> None:
        if not can_create_scout(user, canonical_team):
            raise exceptions.PermissionDenied("Creating a scout requires editor access to skills.")

    @validated_request(
        SignalScoutCreateSerializer,
        responses={
            201: OpenApiResponse(
                response=SignalScoutCreateResponseSerializer,
                description="The scout skill, config, or both were created.",
            ),
            200: OpenApiResponse(
                response=SignalScoutCreateResponseSerializer,
                description="The scout definition already existed; the requested config fields were applied.",
            ),
            400: OpenApiResponse(description="The scout definition, config, or destination is invalid."),
            409: OpenApiResponse(description="A scout with this name already exists with a different definition."),
        },
        summary="Create a scout",
        description=(
            "Create a scout skill and its runnable config atomically. Give it a `display_name` — the "
            "label people read, kept exactly as written — and the scout's permanent skill name is "
            "generated from it, with a numeric suffix when that name is taken, so two scouts may "
            "share a label without sharing an identity. Pass `name` instead to pick that identifier "
            "yourself; any valid skill name works, since the config row is what makes a skill a "
            "scout. The skill always receives the report-channel tools. The optional config controls "
            "schedule, enablement, dry-run posture, network access, and typed destinations such as "
            "Slack. Repeating the same definition is safe and applies any supplied config fields; "
            "reusing an explicit `name` for a different definition returns 409."
        ),
        operation_id="signals_scout_create",
        include_serializer_context=True,
    )
    def create(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        canonical_team = self.team.parent_team or self.team
        user = cast(User, request.user)
        self._assert_can_create_scout(user=user, canonical_team=canonical_team)
        validated = request.validated_data
        # No source here: this endpoint cannot check the caller's access to another product's object,
        # so a scout created through it records no owner. A product that stands scouts up for its own
        # objects calls `create_scout_for_source` after making that check itself.
        definition = {
            "team": canonical_team,
            "user": user,
            "display_name": validated.get("display_name", ""),
            "description": validated["description"],
            "body": validated["body"],
            "files": validated.get("files", []),
            "config_options": validated.get("config", {}),
            "request": request,
            "serializer_context": {**self.get_serializer_context(), "project_id": self.team.project_id},
        }
        # A caller that named the scout keeps that name, conflict and all. One that only gave a
        # display name has no identifier to be held to, so the slug is derived and re-derived until
        # it lands.
        outcome = (
            create_scout_for_source(name=validated["name"], **definition)
            if validated.get("name")
            else create_scout_with_generated_slug(**definition)
        )
        # Hides the suggestion the moment its scout exists, rather than waiting for the read to
        # notice the name is taken — which it only does for enabled scouts and custom drafts.
        if suggestion_id := validated.get("suggestion_id"):
            _mark_suggestion_created(canonical_team.id, suggestion_id, kind="custom", config=outcome.config)
        response = SignalScoutCreateResponseSerializer(
            {"created": outcome.created, "skill": outcome.skill, "config": outcome.config},
            context=scout_config_context(canonical_team, [outcome.skill.name], request),
        )
        return Response(
            response.data,
            status=status.HTTP_201_CREATED if outcome.created else status.HTTP_200_OK,
        )


def _mark_suggestion_created(team_id: int, suggestion_id: str, *, kind: str, config: SignalScoutConfig) -> None:
    # The scout is committed by here, so a failed marker must not answer 500 for a scout that
    # exists. The read still hides the item once the scout is enabled or its name is taken.
    try:
        mark_suggestion_created(
            team_id, suggestion_id, kind=kind, config_id=str(config.id), skill_name=config.skill_name
        )
    except Exception:
        logger.warning(
            "scout_suggestions: failed to mark suggestion created",
            team_id=team_id,
            suggestion_id=suggestion_id,
            exc_info=True,
        )


@lru_cache(maxsize=1)
def _scout_tool_catalogue_payload() -> dict[str, Any]:
    """The rendered tool catalogue.

    The catalogue is built from committed files and code constants, so it is identical for every
    project and every caller. Rendering a thousand tools on each request would be pure waste.
    """
    return dict(ScoutToolCatalogueSerializer(get_scout_tool_catalogue()).data)


def _apply_trial_posture(row: dict[str, Any], trial: SignalScoutRun | None) -> None:
    """Show a trial run its own scout as it runs: emitting, on the trial's model."""
    if trial is not None and row["skill_name"] == trial.skill_name:
        row["emit"] = True
        row["model"] = (trial.metadata or {}).get("model")


class SignalScoutConfigViewSet(ScoutTrialConfigMixin, TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Per-scout config: list, register, tune, and delete each scout's schedule, enablement,
    and emit posture.

    `list` is read (`signal_scout:read`) and side-effect free — the MCP tool is annotated
    `readOnly`, so it must never write. `create`, `partial_update`, and `destroy` are
    user-grantable writes (`signal_scout:write`) — config changes drive spend, so enablement is
    activity-logged and `enabled_by` records who flipped it on. `create` exists so a freshly
    authored skill can be configured immediately instead of waiting for the coordinator tick to
    auto-register a row — and it is the only way a skill without the `signals-scout-` prefix
    becomes a scout, since auto-registration still scans for that prefix. `destroy` removes a row outright — the cleanup path
    for an orphaned config whose skill was archived/deleted, which `partial_update` can only make
    inert (`enabled=false`), not remove.
    """

    serializer_class = SignalScoutConfigSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    # Every action resolves `_canonical_team_id`, so the rows read and written belong to the
    # parent project even on a child-environment URL — and config writes drive spend and the
    # sandbox network posture, so authorization must anchor to the data-owning team.
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "signal_scout"
    queryset = SignalScoutConfig.objects.unscoped()
    lookup_field = "id"
    pagination_class = None

    def dangerously_get_required_scopes(self, request: Request, view) -> list[str] | None:
        # Registering a config puts a skill on the schedule under any name, and the skill body is
        # the run's whole prompt, so `create` carries the skill-authoring scope on top of the config
        # write — the same two-leg gate as creating a scout from scratch and as scout notes.
        # On `partial_update` only setting a `structured_output_schema` escalates, because the
        # schema is rendered verbatim into the run prompt (its `description` fields are free prose).
        # Reads, other config edits, and clearing the schema stay on the base config scopes.
        action = getattr(view, "action", None)
        if action in {"create", "trial", "trial_result"}:
            return ["signal_scout:write", "llm_skill:write"]
        if action == "partial_update" and (
            self._sets_structured_output_schema(request)
            or self._sets_custom_image(request)
            or self._sets_message_routes(request)
        ):
            return ["signal_scout:write", "llm_skill:write"]
        # Running a scout drives spend, so a bare trigger is a config write. A trigger carrying a
        # `note` puts prose in front of a privileged agent, so it escalates to the scopes leaving a
        # scout note needs. An oversized note escalates here too, then the serializer rejects it.
        if action == "run":
            if _manual_run_note(request.data.get("note") if isinstance(request.data, dict) else None):
                return ["signal_scout:write", "llm_skill:write"]
            return ["signal_scout:write"]
        return None

    @staticmethod
    def _sets_structured_output_schema(request: Request) -> bool:
        data = request.data
        return isinstance(data, dict) and data.get("structured_output_schema") is not None

    @staticmethod
    def _sets_message_routes(request: Request) -> bool:
        # A route's `when` is rendered verbatim into the run prompt, and a route decides who the scout
        # can message, so setting routes is skill-authoring-level steering. Clearing them is not.
        # The raw value decides, not the route parser: the serializer coerces entries the parser skips
        # (a numeric `key` becomes a valid slug), so a parsed check would let those through ungated.
        data = request.data
        destinations = data.get("output_destinations") if isinstance(data, dict) else None
        return isinstance(destinations, dict) and bool(destinations.get("messages"))

    @staticmethod
    def _sets_custom_image(request: Request) -> bool:
        data = request.data
        return isinstance(data, dict) and data.get("custom_image_id") is not None

    def _has_skill_editor_access(self) -> bool:
        # RBAC leg of the skill-authoring gates, bound to the canonical team whose scouts read the
        # prompt: session callers (and key holders) must clear the same `llm_skill` editor bar
        # that editing a scout's skill body requires.
        return has_skill_editor_access(cast(User, self.request.user), self.team)

    def _assert_can_register_scout(self) -> None:
        if not self._has_skill_editor_access():
            raise exceptions.PermissionDenied(
                "Registering a scout config requires editor access to skills, since the skill body "
                "is the prompt the scout agent runs."
            )

    def _assert_can_author_structured_output_schema(self) -> None:
        if not self._has_skill_editor_access():
            raise exceptions.PermissionDenied(
                "Setting structured_output_schema requires editor access to skills, since the schema "
                "is read verbatim by the scout agent."
            )

    def _assert_can_set_message_routes(self) -> None:
        if not self._has_skill_editor_access():
            raise exceptions.PermissionDenied(
                "Setting message routes requires editor access to skills, since the scout agent reads each "
                "route's condition verbatim and the route decides who it can message."
            )

    def _assert_can_select_custom_image(self) -> None:
        if not self._has_skill_editor_access():
            raise exceptions.PermissionDenied(
                "Choosing a scout's custom image requires editor access to skills, since the image can "
                "supply instructions the scout agent reads."
            )

    def _assert_can_author_run_note(self) -> None:
        if not self._has_skill_editor_access():
            raise exceptions.PermissionDenied(
                "Adding a note to a run requires editor access to skills, since the scout agent "
                "reads it verbatim. Run the scout without one, or ask an admin for skill editing "
                "access."
            )

    @validated_request(
        query_serializer=SignalScoutConfigListQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutConfigSerializer(many=True),
                description="Per-scout configs for this project, ordered by the name each scout displays under.",
            ),
        },
        summary="List scout configs",
        description=(
            "List the per-(team, skill) scout configs for this project. Each row includes its "
            "`display_name` (the label people read), its `skill_name` (the permanent identifier), its "
            "schedule (rolling `run_interval_minutes`, or a project-local `run_cron_schedule` when "
            "set), `enabled`, `emit` posture, and `tags`. A freshly authored scout skill appears here "
            "once its config is registered, either explicitly via create or by the coordinator's next "
            "tick. Pass `tags` to narrow the fleet to the scouts carrying at least one of the given "
            "labels, `search` to narrow it to the scouts matching a substring of either name, and "
            "`source_product` to narrow it to the scouts another product stood up, such as Slack channel scouts."
        ),
        operation_id="signals_scout_config_list",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        team_id = team.id
        # Don't surface held-back scouts here either — keeps the config read surface consistent
        # with the sync response and the seeding gate, so a withheld scout stays invisible to a
        # held-back team across the whole config API. Storage is untouched; the row reappears if
        # the team is later un-withheld.
        withheld = withheld_skills_for_team(team_id)
        queryset = (
            SignalScoutConfig.objects.unscoped()
            .filter(team_id=team_id)
            .exclude(skill_name__in=withheld)
            # `status_changed_by` is serialized per row, so without the join the fleet read costs
            # one extra query per scout that a person ever turned on or off.
            .select_related("status_changed_by")
        )
        # Any-of, matching how the fleet UI's tag picker reads. `&&` over the array column rather
        # than a join table or a GIN index: the team filter already bounds this to the handful of
        # scouts an org is allowed to create, so there is nothing left for an index to save.
        query = getattr(request, "validated_query_data", None) or {}
        tags = query.get("tags")
        if tags:
            queryset = queryset.filter(tags__overlap=tags)
        # Either name matches, because the two audiences know the scout by different ones: a person
        # types the label they see, a caller holding a stored identifier types the slug.
        if search := query.get("search"):
            queryset = queryset.filter(Q(display_name__icontains=search) | Q(skill_name__icontains=search))
        if source_product := query.get("source_product"):
            queryset = queryset.filter(source_product=source_product)
        # Ordered by the label the reader sees rather than by the identifier, which no surface shows
        # first. A scout with no name of its own falls back to its slug, which is close enough to the
        # label the clients derive from it to keep the two kinds interleaved instead of clumping the
        # unnamed ones at one end.
        configs = list(queryset.order_by(Lower(Coalesce(NullIf("display_name", Value("")), "skill_name"))))
        context = scout_config_context(team, [c.skill_name for c in configs], request)
        serializer = SignalScoutConfigSerializer(configs, many=True, context=context)
        body = serializer.data
        trial = trial_run_for_request(request, team_id)
        for row in body:
            _apply_trial_posture(row, trial)
        return Response(body)

    @extend_schema(
        responses={
            200: OpenApiResponse(response=SignalScoutConfigSerializer, description="The scout config."),
            404: OpenApiResponse(description="Config not found for this project."),
        },
        summary="Get a scout config",
        description=(
            "Return one scout config by its `id`, with every field the list returns: schedule, posture, "
            "output destinations, write grants, pre-check queries, structured output schema, and owners."
        ),
        operation_id="signals_scout_config_retrieve",
    )
    def retrieve(self, request: Request, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        config_id = _parse_run_id_or_404(kwargs)
        config = (
            SignalScoutConfig.objects.unscoped()
            .filter(team_id=team.id, id=config_id)
            .exclude(skill_name__in=withheld_skills_for_team(team.id))
            .select_related("status_changed_by")
            .first()
        )
        if config is None:
            raise exceptions.NotFound()
        context = scout_config_context(team, [config.skill_name], request)
        body = SignalScoutConfigSerializer(config, context=context).data
        _apply_trial_posture(body, trial_run_for_request(request, team.id))
        return Response(body)

    @extend_schema(
        request=SignalScoutConfigCreateSerializer,
        responses={
            201: OpenApiResponse(response=SignalScoutConfigSerializer, description="Created config."),
            200: OpenApiResponse(
                response=SignalScoutConfigSerializer,
                description="A config already existed for this skill; the provided fields were applied to it.",
            ),
            400: OpenApiResponse(
                description=(
                    "No such skill on this project, the name is reserved by the inbox, "
                    "or the project is already at its enabled-scouts maximum."
                )
            ),
            403: OpenApiResponse(description="The caller lacks editor access to skills on this project."),
        },
        summary="Create a scout config",
        description=(
            "Register the config for a skill immediately, without waiting for the coordinator "
            "to auto-register it — and the way to make a skill without the `signals-scout-` "
            "prefix a scout at all. The same call can optionally set "
            "`run_interval_minutes`, a cron `run_cron_schedule`, `enabled`, `emit`, `network_access`, "
            "and output destinations. "
            "The skill must already exist on this project. Upsert: if a config already exists "
            "for the skill, the provided fields are applied to it. Registering puts the skill's "
            "body on the schedule as the scout's prompt, so this call needs `llm_skill:write` and "
            "editor access to skills on top of `signal_scout:write`, like creating a scout."
        ),
        operation_id="signals_scout_config_create",
    )
    def create(self, request: Request, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        team_id = team.id
        self._assert_can_register_scout()
        serializer = SignalScoutConfigCreateSerializer(
            data=request.data,
            context={**self.get_serializer_context(), "project_id": self.team.project_id},
        )
        serializer.is_valid(raise_exception=True)
        skill_name = serializer.validated_data["skill_name"]
        _assert_scout_tool_selection_access(request=request, team=team, data=serializer.validated_data)
        # Upsert, so the grant is compared against whatever row already exists — registering a
        # config for an existing scout is the same widening as patching one. The row stays locked
        # from the comparison to the save, so a grant revoked in between cannot be written back by
        # a request that compared against the old value.
        max_enabled_scouts = max_enabled_scouts_for_team(team_id)
        with (
            TrialService(team).enroll_on_activation(
                user=cast(User, request.user),
                api_scopes=get_authenticator_scopes(request.successful_authenticator),
                enabled=serializer.validated_data.get(
                    "enabled", not SignalScoutConfig.objects.for_team(team_id).filter(skill_name=skill_name).exists()
                ),
            ),
            transaction.atomic(),
        ):
            existing = (
                SignalScoutConfig.objects.unscoped()
                .select_for_update()
                .filter(team_id=team_id, skill_name=skill_name)
                .first()
            )
            # This endpoint upserts, so a create body lands on an existing row as an edit — and
            # `enabled` / `emit` are among the fields it applies.
            guard_scout_lifecycle_fields(
                request=request,
                team=team,
                skill_name=skill_name,
                config=existing,
                requested=request.data,
                action="create",
            )
            if not LLMSkill.objects.filter(team_id=team_id, name=skill_name, is_latest=True, deleted=False).exists():
                raise exceptions.ValidationError(
                    {"skill_name": "No skill with this name exists on this project. Author the skill first."}
                )
            # Explicit registration of a scout — stamp the skill's server-owned category so it shows on
            # the skills UI's Scouts tab immediately, without waiting for the next coordinator reconcile.
            ensure_scout_category(team_id, skill_name=skill_name)
            tunables = {key: value for key, value in serializer.validated_data.items() if key != "skill_name"}
            config, created = _upsert_scout_config(
                team_id=team_id,
                skill_name=skill_name,
                tunables=tunables,
                request=request,
                serializer_context={**self.get_serializer_context(), "project_id": self.team.project_id},
                max_enabled_scouts=max_enabled_scouts,
            )
        context = scout_config_context(team, [config.skill_name], request)
        return Response(
            SignalScoutConfigSerializer(config, context=context).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        request=SignalScoutConfigUpdateSerializer,
        responses={
            200: OpenApiResponse(response=SignalScoutConfigSerializer, description="Updated config."),
            400: OpenApiResponse(
                description="Invalid fields, or enabling would exceed the project's enabled-scouts maximum."
            ),
            404: OpenApiResponse(description="Config not found for this project."),
        },
        summary="Update a scout config",
        description=(
            "Tune one scout: change its schedule (rolling `run_interval_minutes`, or a cron "
            "`run_cron_schedule` that takes precedence when set), `enabled`, `emit` (dry-run) "
            "posture, `network_access` (trusted-domain allowlist vs full access for the scout's "
            "sandbox), or output destinations. `skill_name` is fixed. Enabling records `enabled_by` "
            "and is activity-logged since it drives spend."
        ),
        operation_id="signals_scout_config_update",
    )
    def partial_update(self, request: Request, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        team_id = team.id
        _assert_scout_tool_selection_access(request=request, team=team, data=request.data)
        if self._sets_structured_output_schema(request):
            self._assert_can_author_structured_output_schema()
        if self._sets_custom_image(request):
            self._assert_can_select_custom_image()
        if self._sets_message_routes(request):
            self._assert_can_set_message_routes()
        config_id = _parse_run_id_or_404(kwargs)
        repositories_checked = _precheck_scout_repositories(request, team=team, config_id=config_id)
        # The row stays locked from the grant comparison to the save. A whole-config resend that
        # compared against the grant before a concurrent revoke would otherwise write it back,
        # because a model save writes every column off the instance it loaded.
        max_enabled_scouts = max_enabled_scouts_for_team(team_id)
        with (
            TrialService(team).enroll_on_activation(
                user=cast(User, request.user),
                api_scopes=get_authenticator_scopes(request.successful_authenticator),
                enabled=serializers.BooleanField().run_validation(request.data.get("enabled", False)),
            ),
            transaction.atomic(),
        ):
            config = (
                SignalScoutConfig.objects.unscoped().select_for_update().filter(team_id=team_id, id=config_id).first()
            )
            if config is None:
                raise exceptions.NotFound()
            # Read off the raw body under the row lock: the serializer has not run yet, and a lock
            # cleared between the check and the save would otherwise let the same request pause the scout.
            guard_scout_lifecycle_fields(
                request=request,
                team=team,
                skill_name=config.skill_name,
                config=config,
                requested=request.data,
                action="partial_update",
            )
            serializer = SignalScoutConfigUpdateSerializer(
                config,
                data=request.data,
                partial=True,
                context={
                    **self.get_serializer_context(),
                    "project_id": self.team.project_id,
                    REPOSITORIES_REACHABILITY_CHECKED_CONTEXT_KEY: repositories_checked,
                },
            )
            serializer.is_valid(raise_exception=True)
            # Attribution only, not a config field, so it must not count as an edit of the config.
            suggestion_id = serializer.validated_data.pop("suggestion_id", None)
            serializer.validated_data.update(
                _resolve_scout_config_grants(
                    request=request,
                    team=team,
                    skill_name=config.skill_name,
                    config=config,
                    data=serializer.validated_data,
                )
            )
            enabling = not config.enabled and serializer.validated_data.get("enabled")
            if enabling:
                _reject_if_enabled_cap_reached(team_id, config.skill_name, cap=max_enabled_scouts)
            # Fold `enabled_by` into the same save so enabling logs one activity entry, not two.
            # An explicit enable of a seeded row nobody switched on records the caller too, except on a
            # locked row, where `enabled_by` decides who holds the lock and a no-op enable skips the gate.
            save_kwargs: dict[str, Any] = {}
            if enabling or (
                serializer.validated_data.get("enabled")
                and config.enabled_by_id is None
                and not config.lifecycle_locked
            ):
                save_kwargs["enabled_by"] = request.user
            instance = serializer.save(**save_kwargs)
        if suggestion_id and instance.enabled:
            _mark_suggestion_created(team_id, suggestion_id, kind="canonical", config=instance)
        context = scout_config_context(team, [instance.skill_name], request)
        return Response(SignalScoutConfigSerializer(instance, context=context).data)

    @validated_request(
        request_serializer=SignalScoutManualRunRequestSerializer,
        responses={
            202: OpenApiResponse(
                response=SignalScoutManualRunSerializer,
                description="A run was dispatched. It executes asynchronously; poll the scout's runs for the result.",
            ),
            400: OpenApiResponse(description="The note is longer than the limit."),
            403: OpenApiResponse(
                description="Signals scouts are not enabled for this project, or the caller may not steer a run with a note."
            ),
            404: OpenApiResponse(description="Config not found for this project (or the scout is withheld)."),
            409: OpenApiResponse(description="A run for this scout is already in progress."),
            429: OpenApiResponse(
                description="Self-driving is paused at the project's pull request limit, or the project is over its daily report limit or its daily scout run budget; try again later."
            ),
        },
        summary="Run a scout now",
        description=(
            "Dispatch one on-demand run of this scout immediately, regardless of its schedule. "
            "Useful to test a scout right after authoring it, or to refresh its findings on demand. "
            "The run executes asynchronously on the worker and inherits every guard the scheduled "
            "path has: it is forbidden if scouts are not enabled for the project (403), and skipped "
            "if self-driving is paused at the project's pull request limit, or the project is over "
            "its daily report limit or daily run budget (429), or a run for this scout is already "
            "in progress (409). A manual run counts "
            "against the same daily run "
            "budget as scheduled runs, so repeated manual runs of the same scout can exhaust the "
            "project's daily allowance. A manual run does not change the scout's schedule or "
            "`last_run_at`. A disabled scout can still be run this way (to test before enabling). "
            "Pass an optional `note` to steer this one run without leaving a scout note that would "
            "steer every later run too. Returns immediately with the workflow id: poll the scout's "
            "runs for the result."
        ),
        operation_id="signals_scout_config_run",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="run",
        # No `required_scopes` here: it would win over `dangerously_get_required_scopes`, which is
        # where a run carrying a `note` escalates to the skill-authoring scopes.
    )
    def run(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        team_id = _canonical_team_id(self)
        # A note clears the same RBAC bar as leaving a scout note. A plain trigger does not.
        note = _manual_run_note(request.validated_data.get("note"))
        if note:
            self._assert_can_author_run_note()
        config_id = _parse_run_id_or_404(kwargs)
        config = SignalScoutConfig.objects.unscoped().filter(team_id=team_id, id=config_id).first()
        if config is None:
            raise exceptions.NotFound()
        skill_name = config.skill_name
        if skill_name in SYSTEM_SCOUT_NAMES:
            raise exceptions.ValidationError("This scout runs once during onboarding.")
        # A withheld scout is invisible across the whole config API (it's excluded from list), so a
        # run request for one is a 404 here too — and the runner would refuse it anyway. Resolved
        # against the canonical team, matching `list`/`sync`.
        if skill_name in withheld_skills_for_team(team_id):
            raise exceptions.NotFound()

        # A config can outlive its skill (the list serializer tolerates a missing skill). Dispatching
        # for one would 202 + hand back a workflow id, but the runner's `load_skill_for_run` raises
        # `SkillNotFoundError` before any run row exists — so polling never shows a result. Reject up
        # front, mirroring `create`'s latest-non-deleted-skill check. The config is effectively dead
        # without its skill, so this is a 404 alongside the withheld branch above.
        if not LLMSkill.objects.filter(team_id=team_id, name=skill_name, is_latest=True, deleted=False).exists():
            raise exceptions.NotFound()

        # Honor the fleet-level controls the scheduled coordinator enforces before it would ever
        # dispatch this scout: the enrollment kill switch (`skip_team_ids` / not-enrolled → 403) and
        # the per-team daily run budget (`max_runs_per_day` → 429). Without these, a manual trigger
        # would bypass a rollout/kill-switch the operator set in the flag, and let repeated runs
        # exceed the daily cap the scheduled path respects.
        _reject_if_manual_run_suppressed(team_id)

        # Fail-fast guards so the trigger can't be gamed into churning workflows or spend. All are
        # re-checked authoritatively downstream (quota and daily report limit in the run activity,
        # single-flight in the runner and at the Temporal server), but rejecting here avoids
        # dispatching a workflow that would only be skipped, and turns the common cases into clean
        # 429/409 responses. Shared with the workflow-triggered path (see `run_gates`).
        # `organization` is select_related for the spend gate's quota-pause capture.
        team = Team.objects.select_related("organization").get(pk=team_id)
        for rejection in (
            check_spend_gates(team),
            check_scout_spend_limit(config),
            check_run_in_flight(team_id, skill_name),
        ):
            if rejection is not None:
                _raise_rejection(rejection)

        # Deferred: keeps the heavy Signals Temporal workflow/activity graph (dragged in by the
        # `products.signals.backend.temporal` package aggregator) off the route-load path — this viewset
        # is imported by routes.py just to register routes, so a module-level import would make every
        # API/schema route load pay the full graph.
        from products.signals.backend.temporal.agentic.scout_scheduler import (
            start_manual_signals_scout_run,  # noqa: PLC0415
        )

        try:
            workflow_id = start_manual_signals_scout_run(
                sync_connect(), team_id=team_id, skill_name=skill_name, run_note=note or None
            )
        except WorkflowAlreadyStartedError:
            # A run for this scout was dispatched between the in-flight check and the start call —
            # the Temporal server's id-conflict policy single-flights it. Surface the same 409.
            raise Conflict()

        logger.info(
            "signals_scout: manual run dispatched",
            team_id=team_id,
            skill_name=skill_name,
            workflow_id=workflow_id,
            user_id=request.user.pk,
            # Whether the run was steered, never the steering itself.
            has_note=bool(note),
        )
        return Response(
            SignalScoutManualRunSerializer(
                {"skill_name": skill_name, "workflow_id": workflow_id, "started": True}
            ).data,
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response=SignalScoutRunDetailSerializer,
                description="The run finished before the stop reached it. It is returned unchanged.",
            ),
            202: OpenApiResponse(response=SignalScoutRunDetailSerializer, description="The stop was accepted."),
            400: OpenApiResponse(description="The run is not a cloud run, so it cannot be stopped here."),
            404: OpenApiResponse(
                description="Config not found for this project (or the scout is withheld), or the scout has no run in progress."
            ),
            503: OpenApiResponse(description="The stop could not reach the run's workflow. It is safe to try again."),
        },
        summary="Stop a scout's run",
        description=(
            "Stop the run of this scout that is in progress now. The run is cancelled the same way as a "
            "task run cancel: the agent is interrupted, the sandbox is torn down, and the run is marked "
            "cancelled, so the scout can run again. Idempotent: a run that already finished is returned "
            "unchanged. Returns 404 when the scout has no run in progress."
        ),
        operation_id="signals_scout_config_stop",
    )
    @action(detail=True, methods=["post"], url_path="stop", required_scopes=["signal_scout:write"])
    def stop(self, request: Request, *args, **kwargs) -> Response:
        team_id = _canonical_team_id(self)
        config_id = _parse_run_id_or_404(kwargs)
        config = SignalScoutConfig.objects.unscoped().filter(team_id=team_id, id=config_id).first()
        if config is None or config.skill_name in withheld_skills_for_team(team_id):
            raise exceptions.NotFound()
        live_run = (
            live_lane_runs(scout_lane_runs(team_id, config.skill_name))
            .order_by("-created_at")
            .values_list("id", "task_run_id", "task_run__task_id")
            .first()
        )
        if live_run is None:
            raise exceptions.NotFound("This scout has no run in progress.")
        run_id, task_run_id, task_id = live_run

        # Deferred: the cancellation facade imports the Tasks Temporal workflow graph. See `run`.
        from products.tasks.backend.facade import cancellation as tasks_cancellation  # noqa: PLC0415

        user = cast(User, request.user)
        outcome, _ = tasks_cancellation.cancel_task_run(
            task_run_id,
            task_id,
            team_id,
            source="scout_stop",
            requested_by_user_id=user.id,
            requested_by_distinct_id=user.distinct_id,
        )
        if outcome == "not_cloud":
            raise exceptions.ValidationError("Only cloud runs can be stopped.")
        if outcome == "unavailable":
            raise StopUnavailable()
        detail = get_run(team_id=team_id, run_id=str(run_id))
        if outcome == "not_found" or detail is None:
            raise exceptions.NotFound()
        logger.info(
            "signals_scout: run stop requested",
            team_id=team_id,
            skill_name=config.skill_name,
            run_id=str(run_id),
            outcome=outcome,
            user_id=user.pk,
        )
        return Response(
            SignalScoutRunDetailSerializer(
                detail.as_dict(),
                context={"may_read_reports": _may_read_reports(request, self, self.team.parent_team or self.team)},
            ).data,
            status=status.HTTP_202_ACCEPTED if outcome == "accepted" else status.HTTP_200_OK,
        )

    @validated_request(
        request_serializer=SignalScoutPrecheckTestRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutPrecheckTestSerializer,
                description="What the pre-check returns now, and whether a scheduled run would start.",
            ),
            400: OpenApiResponse(description="The scout has no saved pre-check and the request gives no query."),
            404: OpenApiResponse(description="Config not found for this project."),
        },
        summary="Test a scout pre-check",
        description=(
            "Run a scout's pre-check query once and return its rows, without starting a run and without "
            "saving anything. The query gets the same `{since}` and `{now}` values the next scheduled run "
            "would get, so the result says whether that run would start or skip. Pass `precheck_query` to "
            "try a query before you save it, or omit it to try the effective one: the saved query, or the "
            "default the scout's skill ships. A query error comes back in "
            "the `error` field with a 200, because a scheduled run treats it as a reason to run."
        ),
        operation_id="signals_scout_config_precheck_test",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="precheck_test",
        # The query reads project data and returns it, so the caller needs the query read scope too.
        required_scopes=["signal_scout:read", "query:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def precheck_test(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        config_id = _parse_run_id_or_404(kwargs)
        config = SignalScoutConfig.objects.for_team(team.id).filter(id=config_id).first()
        if config is None or config.skill_name in withheld_skills_for_team(team.id):
            raise exceptions.NotFound()
        query = request.validated_data.get("precheck_query")
        if not query:
            # Never saved. A scout with its pre-check turned off can still test the query it would use.
            config.precheck_disabled = False
            query = resolve_effective_precheck(
                config, is_canonical=scout_skill_is_canonical(team.id, config.skill_name)
            ).query
        if not query:
            raise exceptions.ValidationError({"precheck_query": "This scout has no pre-check query. Give one to test."})
        result = dry_run_scout_precheck(team, config, query, user=cast(User, request.user))
        acting_user = User.objects.filter(pk=result.acting_user_id).first() if result.acting_user_id else None
        return Response(
            SignalScoutPrecheckTestSerializer({**dataclasses.asdict(result), "acting_user": acting_user}).data
        )

    @extend_schema(
        request=None,
        responses={
            204: OpenApiResponse(description="Config deleted."),
            400: OpenApiResponse(description="This scout is operational and cannot be deleted."),
            404: OpenApiResponse(description="Config not found for this project."),
        },
        summary="Delete a scout config",
        description=(
            "Delete one scout config by its `id`, removing the per-(team, skill) schedule/emit row "
            "outright. The point is cleaning up an orphaned config whose skill was "
            "archived or deleted — it lingers in `list` with an empty `description`, never runs (the "
            "coordinator skips it and the skill can't load), but can't otherwise be removed over the "
            "API. Deletion is activity-logged. Note: auto-registration only scans live "
            "`signals-scout-*` skills, so a config deleted for one of those is back on the "
            "coordinator's next tick. A scout under any other name does not come back on its own: "
            "its config stays deleted until you re-register it, and its skill still reads as a "
            "scout meanwhile. To retire a live scout, archive its skill (or set `enabled=false` to "
            "make it inert) rather than deleting the config. A scout whose `scout_role` is "
            "`operational` cannot be deleted: it is part of the self-driving system rather than "
            "the project's own fleet."
        ),
        operation_id="signals_scout_config_destroy",
    )
    def destroy(self, request: Request, *args, **kwargs) -> Response:
        team_id = _canonical_team_id(self)
        config_id = _parse_run_id_or_404(kwargs)
        config = SignalScoutConfig.objects.unscoped().filter(team_id=team_id, id=config_id).first()
        if config is None:
            raise exceptions.NotFound()
        # Never the orphan cleanup this endpoint is for, because an operational scout's skill
        # ships on disk and the next coordinator tick seeds the row straight back.
        info = _skill_info_for(team_id, [config.skill_name]).get(config.skill_name)
        if info is not None and info.role == SCOUT_ROLE_OPERATIONAL:
            raise exceptions.ValidationError(
                "This scout watches the self-driving system itself, so it can't be deleted. "
                "Switch it off in its settings if you need it to stop running."
            )
        if config.lifecycle_locked:
            assert_can_change_scout_lifecycle(
                request=request,
                team=_canonical_team(self),
                skill_name=config.skill_name,
                config=config,
                action="destroy",
            )
        capture_background_scout_opted_out(
            config=config, user=request.user if isinstance(request.user, User) else None, action=OPT_OUT_DELETED
        )
        # Delete on the instance (not the queryset) so ModelActivityMixin's delete hook fires —
        # config changes drive spend and are activity-logged, removals included.
        config.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        query_serializer=ScoutFleetSyncQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=SignalScoutConfigSerializer(many=True),
                description="The team's full scout fleet after the sync, ordered by skill name.",
            ),
        },
        summary="Sync scout configs",
        description=(
            "Materialize the scout fleet for this project on demand (idempotent): seed the "
            "canonical `signals-scout-*` skills, create a default-schedule config for any scout "
            "lacking one, retire the skills whose canonical scout no longer ships, and return all "
            "scout configs. Normally the Temporal coordinator does this on its next tick; this "
            "action exists so the scout UIs and setup flows (e.g. the wizard's self-driving "
            "program) can hand the user a tunable fleet immediately. With surface=onboarding, "
            "new configs stay disabled until explicitly activated."
        ),
        operation_id="signals_scout_config_sync",
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="sync",
        # Custom actions need explicit scopes — see the `current` action's note on the
        # "no scopes declared" rejection branch in `posthog/permissions.py`. Write scope:
        # the sync materializes configs and can enable fresh ones outside onboarding.
        required_scopes=["signal_scout:write"],
        pagination_class=None,
    )
    def sync(self, request: ValidatedRequest, *args, **kwargs) -> Response:
        # Scout rows persist under the canonical parent team (see `_canonical_team_id`);
        # seed and register against that team so child-environment requests don't fork
        # a second fleet.
        team = self.team if self.team.parent_team_id is None else Team.objects.get(id=self.team.parent_team_id)
        surface = request.validated_query_data.get("surface")
        withheld = materialize_scout_fleet(
            team,
            surface=surface,
            activation=TrialService(team).enroll_on_activation(
                user=cast(User, request.user),
                enabled=surface in (None, "wizard"),
                api_scopes=get_authenticator_scopes(request.successful_authenticator),
            ),
        )
        # Exclude held-back scouts from the materialized fleet response too: a scout that was
        # previously seeded and later withheld still has a row, and surfacing it here would
        # advertise an unreleased scout despite the holdback. Storage is left untouched (no
        # tombstone/disable) — the row reappears if the team is later un-withheld.
        configs = (
            SignalScoutConfig.objects.unscoped()
            .filter(team_id=team.id)
            .exclude(skill_name__in=withheld)
            .order_by("skill_name")
        )
        context = scout_config_context(team, [c.skill_name for c in configs], request)
        return Response(SignalScoutConfigSerializer(configs, many=True, context=context).data)

    @validated_request(
        query_serializer=ScoutPublishHandoverQuerySerializer,
        responses={
            200: OpenApiResponse(
                response=ScoutPublishHandoverSerializer,
                description="Scouts that would start acting as the caller.",
            ),
        },
        summary="Preview which scouts a skill publish hands over",
        description=(
            "A scout runs as the author of the latest version of its skill. Return the scouts on this project "
            "whose runs start acting as the caller, with their current write access, report actions and custom "
            "image, once the caller publishes a new version of `skill_name`. Read-only."
        ),
        operation_id="signals_scout_config_publish_handover",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="publish-handover",
        pagination_class=None,
        required_scopes=["signal_scout:read"],
    )
    def publish_handover(self, request: Request, *args, **kwargs) -> Response:
        team = _canonical_team(self)
        skill_name = request.validated_query_data["skill_name"]
        configs = (
            SignalScoutConfig.objects.unscoped()
            .filter(team_id=team.id, skill_name=skill_name)
            .exclude(skill_name__in=withheld_skills_for_team(team.id))
        )
        scouts = [
            config
            for config in configs
            if resolve_scout_acting_user_id(team, config.skill_name, config) != request.user.pk
        ]
        return Response(ScoutPublishHandoverSerializer({"scouts": scouts}).data)

    @extend_schema(
        responses={
            200: OpenApiResponse(
                response=ScoutToolCatalogueSerializer,
                description="Every catalogued MCP tool, with the scout scope postures to read it against.",
            ),
        },
        summary="List the MCP tool catalogue",
        description=(
            "List every MCP tool a scout could be configured with. Each entry carries the tool's name, "
            "label, one-line summary, category, and required scopes, plus `holdable`: whether a scout run "
            "can hold every scope the tool needs, and `missing_scopes`: what it would have to be granted "
            "on top of the baseline preset. The response also returns the scout scope presets and the "
            "write scopes a person can grant to one scout, so a caller can show why a tool is out of "
            "reach. Tools a successor has replaced are left out. A tool can carry a `feature_flag`, which "
            "resolves per project: evaluate it for the project you are configuring before you offer the "
            "tool. Read-only, and the same for every project."
        ),
        operation_id="signals_scout_config_tool_catalogue",
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="tool_catalogue",
        url_name="tool-catalogue",
        pagination_class=None,
        # Custom actions need explicit scopes, as the `sync` action above notes. This one reads
        # committed definition files and constants, so it uses the public read scope.
        required_scopes=["signal_scout:read"],
    )
    def tool_catalogue(self, request: Request, *args, **kwargs) -> Response:
        return Response(_scout_tool_catalogue_payload())
