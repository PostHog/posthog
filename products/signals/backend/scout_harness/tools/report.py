"""Report-authoring harness tools: the second emit channel (`emit_report` / `edit_report`).

Where `emit.py` forwards a weak signal through `emit_signal()` and lets the pipeline decide, these
tools let an opted-in scout author or edit a full `SignalReport` directly. They are thin harness
adapters: input validation + the shared preflight gates + attribution, then calls into the sanctioned
`scout_report/` service (`judge_scout_report` + `create_scout_report` for emit; `update_scout_report` /
`append_report_note` for edit). The tool never touches `SignalReport` or the embeddings pipeline itself
— that boundary lives in the service (see `scout_harness/AGENTS.md`).

Opt-in is by `allowed_tools`: a scout gets these only if its skill lists `emit_report` / `edit_report`,
intersected with what `tools/__init__.py` re-exports.

`emit_report` carries an idempotency key, so a retried emission returns the report the first call
authored instead of a second one. The key is the caller's `idempotency_key` when it supplies one, and
the report's own content when it doesn't, scoped to the authoring run except for the one-time
first-report scout's project key. This covers the
retry a scout sends after a proxy timeout, not cross-run dedup: telling one run's finding from a
previous run's is still the vanilla inbox tools (`inbox-reports-list` / `inbox-reports-retrieve`) plus
a `report:<domain>:<entity>` scratchpad key the scout maintains. The one cross-run check the server
makes is on `source_issues`: `emit_report` refuses a report for a GitHub issue that an open report
already names, and returns that report (`source_issue_already_reported`). `edit_report` remains NOT
idempotent — a retried edit appends a second note.
"""

from __future__ import annotations

import json
import uuid
import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from functools import wraps
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar, cast

from django.db import transaction
from django.utils import timezone

import posthoganalytics
from asgiref.sync import async_to_sync
from pydantic import JsonValue, ValidationError

from posthog.api.capture import capture_internal
from posthog.clickhouse.query_tagging import private_capture_context
from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.git import extract_linked_repo
from posthog.llm.gateway_client import private_scout_gateway
from posthog.models import Team
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.sync import database_sync_to_async

from products.signals.backend.artefact_schemas import (
    MAX_PULL_REQUESTS_PER_WRITE,
    MAX_REPORT_LINKS_PER_WRITE,
    MAX_SOURCE_ISSUES_PER_WRITE,
    ActionabilityAssessment,
    ActionabilityChoice,
    Priority,
    PriorityAssessment,
    ReportLink,
    SafetyJudgment,
    SourceIssue,
    SuggestedReviewerEntry,
    SuggestedReviewers,
)
from products.signals.backend.briefing_reports import SUMMARY_LEAD_LIMIT, summary_lead
from products.signals.backend.constants import FIRST_REPORT_SCOUT, first_report_idempotency_key
from products.signals.backend.enums import ReportLinkKind
from products.signals.backend.models import (
    MAX_SCOUT_CONTENT_REVISIONS,
    MAX_SCOUT_REPORT_NOTES,
    ArtefactAttribution,
    SignalReport,
    SignalScoutConfig,
    SignalScoutRun,
    SignalSourceConfig,
)
from products.signals.backend.repo_corrections import SCOUT_REPOSITORY_REASON, sanitized_repository
from products.signals.backend.report_charts import ChartSize, ReportChart, chart_batch_error
from products.signals.backend.report_content_gates import organization_report_metrics_enabled
from products.signals.backend.report_generation.resolve_reviewers import (
    ReviewerIdentitySet,
    get_org_member_github_logins_by_user_uuid,
    resolve_org_github_login_to_users,
    resolve_org_users_by_uuid,
)
from products.signals.backend.report_generation.select_repo import (
    RepoSelectionResult,
    persisted_repo_selection,
    repo_selection_set_by_person,
)
from products.signals.backend.report_metrics import (
    ReportMetric,
    ReportMetricKind,
    ReportMetricRole,
    ReportMetricValueFormat,
    metric_batch_error,
)
from products.signals.backend.report_prompts import normalize_suggested_prompts, suggested_prompts_batch_error
from products.signals.backend.report_tags import normalize_report_tags
from products.signals.backend.report_urls import ReportLinkSource, build_report_url
from products.signals.backend.reviewer_rules import (
    ReviewerProposal,
    ReviewerRules,
    StaleReviewerProposal,
    contains_reviewer,
)
from products.signals.backend.scout_harness.prompt import is_self_improvement_title
from products.signals.backend.scout_harness.scout_naming import scout_display_name
from products.signals.backend.scout_harness.skill_loader import resolve_skill_owner_user_uuids
from products.signals.backend.scout_harness.slack_delivery_queue import queue_configured_scout_slack_delivery
from products.signals.backend.scout_harness.tools.emit import (
    SCOUT_SIGNAL_WEIGHT,
    SOURCE_PRODUCT,
    SOURCE_TYPE,
    # Shared harness gates/attribution — the report channel applies the same preflight as emit.
    _preflight_emit_gates,
    remediation_for_skip,
)
from products.signals.backend.scout_harness.tools.notes import MAX_NOTE_CONTENT_LENGTH
from products.signals.backend.scout_harness.tools.report_author import USER_REPORT_DAILY_LIMIT_REASON, ReportAuthor
from products.signals.backend.scout_harness.tools.report_quality import (
    STALE_BRIEF_HINT,
    QualityHint,
    ReportQualityHintField,
    ReportQualityHintSeverity,
    apply_report_quality_checks,
    repair_report_brief,
    repair_suggested_prompts,
)
from products.signals.backend.scout_harness.tools.scratchpad import run_wrote_spend_suggestion
from products.signals.backend.scout_harness.trial_gateway import create_trial_gateway_token, revoke_trial_gateway_token
from products.signals.backend.scout_report import (
    INFERRED_REPOSITORY_REASON,
    MAX_REPORT_SIGNALS,
    ExistingScoutReport,
    InvalidScoutReportError,
    ReviewerClearNeedsReason,
    ScoutReportAlreadyEmittedError,
    ScoutReportSignal,
    SourceIssueAlreadyReportedError,
    add_scout_report_reviewers,
    append_report_evidence,
    append_report_links,
    append_report_note,
    append_report_source_issues,
    create_scout_report,
    decided_report_repository,
    emit_appended_report_evidence,
    find_scout_report_by_idempotency_key,
    get_content_revision_count,
    get_scout_report_brief,
    get_scout_report_capture_snapshot,
    get_scout_report_decision_contents,
    get_scout_report_signal_count,
    get_scout_report_status,
    get_scout_report_title,
    link_scout_report_pull_requests,
    missing_link_targets,
    prepare_scout_supersession,
    record_content_revision,
    record_implementation_decision,
    record_report_edit,
    record_scout_run_task_artefact,
    resolve_scout_report_pull_requests,
    scout_report_exists,
    scout_report_provenance,
    scout_task_run_content,
    set_report_charts,
    set_report_metrics,
    set_report_suggested_prompts,
    set_scout_report_brief,
    set_scout_report_decision,
    set_scout_report_inferred_repository,
    set_scout_report_repository,
    set_scout_report_reviewers,
    set_scout_report_tags,
    update_scout_report,
    validate_scout_report,
    validate_scout_report_text,
)
from products.signals.backend.scout_report.judge import (
    ScoutReportJudgement,
    judge_edited_report_content,
    judge_scout_report,
)
from products.signals.backend.slack_formatting import strip_chart_references
from products.signals.backend.source_issues import (
    parse_source_issue_url,
    reported_source_issue,
    source_issue_author_reviewers,
    source_issues_by_report,
)
from products.signals.backend.supersession import NO_IMPLEMENTATION_CONTEXT
from products.signals.backend.trial.direct_reports import funded_report, funded_report_sync
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.repo_selection_types import ReportResearchContext

if TYPE_CHECKING:
    from products.signals.backend.scout_harness.trial_state import ScoutTrialStore, TrialReport

logger = logging.getLogger(__name__)
_Parameters = ParamSpec("_Parameters")
_Return = TypeVar("_Return")

# Defensive caps at the tool boundary (the service caps signals too; these bound caller input early).
MAX_REPORT_TITLE_LENGTH = 300
MAX_SUGGESTED_REVIEWERS = 10
# Bound the free-text the scout supplies before any of it is rendered into the safety-judge prompt or
# the embedding requests — a report can carry up to MAX_REPORT_SIGNALS evidence items, so an unbounded
# per-item description (or summary) lets one malformed call spend/fail on a huge LLM prompt.
MAX_EVIDENCE_DESCRIPTION_LENGTH = 4000
MAX_REPORT_SUMMARY_LENGTH = 20000
# The caller-supplied part of an emit key, bounded so the stored key (run id + this) fits the column.
MAX_IDEMPOTENCY_KEY_LENGTH = 200

# Repository modes for `emit_report`, mirroring `custom_agent`'s three-mode contract:
#   "owner/repo" -> that repo; NO_REPO -> explicitly no repo (lands without a draft PR);
#   omitted (None) -> no repository unless the report links exactly one connected repo, never autostart
#   eligible. The scout decides the repository; the report tools never run a selector for it.
NO_REPO = "NO_REPO"


@dataclass(frozen=True)
class ReportEvidence:
    """One observation backing an authored report — becomes a bound `document_embeddings` signal row."""

    description: str
    source_id: str


@dataclass(frozen=True)
class ReportChartInput:
    """One chart a scout attaches to a report, before validation — stored on the report's `charts`
    and rendered in the inbox. `chart_id` is the scout's own slug (see `ReportChart`), which the
    summary can reference to place the chart inline."""

    chart_id: str
    title: str
    query: dict[str, Any]
    caption: str | None = None
    size: ChartSize | None = None


@frozen
class ReportMetricComparisonInput:
    value: float
    label: str


@frozen
class ReportMetricInput:
    """One typed report measurement before shared validation and persistence."""

    metric_id: str
    title: str
    kind: ReportMetricKind
    query: dict[str, Any]
    role: ReportMetricRole = "supporting"
    value: float | None = None
    value_at: str | None = None
    series: list[float] | None = None
    value_format: ReportMetricValueFormat = "number"
    unit: str | None = None
    caption: str | None = None
    comparison: ReportMetricComparisonInput | None = None


@dataclass(frozen=True)
class ReportLinkInput:
    """One typed, directed link to write on the report: "this report `kind` that report"."""

    kind: str
    report_id: str
    reason: str | None = None


@dataclass(frozen=True)
class ReviewerInput:
    """One reviewer a scout supplies to `emit_report` / `edit_report` — by `github_login`, `user_uuid`, or both.

    Mirrors the inbox `SuggestedReviewerEntryWriteSerializer`: at least one of the two must be set. A
    `user_uuid` is resolved server-side to the org member's linked GitHub login (and wins over a
    supplied `github_login` when both are given), so a scout that only knows a PostHog user — e.g.
    routing a report to an account owner — can route it without first looking up the handle.
    `reason` is the evidence behind the pick (recent author on the affected surface, human
    correction, …), persisted on the artefact so the routing is auditable without the run
    transcript."""

    github_login: str | None = None
    user_uuid: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class EmitReportResult:
    """Outcome of an `emit_report` call.

    The report is always persisted when not gate-skipped (so the agent can edit/dedup against
    `report_id` even when it was suppressed). `emitted` means it actually surfaced in the inbox
    (status READY or PENDING_INPUT); a safety-suppressed or not-actionable report has emitted=False.
    `skipped_reason` is set only when the call created no report: a preflight gate stopped it, or an open
    report already names one of its `source_issues` (`source_issue_already_reported`). For that refusal
    `report_id` and `status` describe the open report, so the scout can edit it.
    `remediation` carries a one-line, scout-actionable next step for that skip (see
    `EMIT_SKIP_REMEDIATION`) so a gate-skipped report isn't a dead end — the scout learns why its
    report was dropped and how to unblock it rather than losing a full run to a silent skip.
    `idempotent_replay` means this call authored nothing because its emit key already had a report:
    the fields above describe that first report, so the caller reads its own emission back.
    `quality_hints` lists the quality checks the title, summary, brief, or suggested prompts matched (see
    `report_quality.py`).
    """

    report_id: str | None
    status: str | None
    emitted: bool
    skipped_reason: str | None
    safety_explanation: str | None
    remediation: str | None = None
    idempotent_replay: bool = False
    quality_hints: tuple[QualityHint, ...] = ()


@dataclass(frozen=True)
class EditReportWarning:
    """A request field the edit could not apply, while the rest of the edit landed."""

    field: str
    message: str


@dataclass(frozen=True)
class EditReportResult:
    report_id: str
    updated_fields: list[str]
    note_appended: bool
    reviewers_set: bool = False
    # Whether the edit wrote a new repository selection — the correction path for a report that
    # surfaced against the wrong codebase. True for a cleared selection too, since that is a write.
    repository_set: bool = False
    # How many observations this edit added to the report's evidence rail. Additive, so a plain count
    # rather than the nullable "set or untouched" the replace-semantics fields below carry.
    evidence_appended: int = 0
    # How many charts the report now shows, or None when the edit left its charts as they were (the
    # field omitted, or a re-send of what was already stored). Nullable rather than 0-for-untouched
    # because taking a report's charts down is itself a real outcome, and 0 would otherwise mean both
    # "cleared" and "never touched".
    charts_set: int | None = None
    # How many typed impact metrics the report now shows, or None when untouched/unchanged.
    metrics_set: int | None = None
    # How many prompts the report now suggests, or None when the edit left them as they were.
    # Nullable for the same reason `charts_set` is: taking the suggestions down reports 0, and 0
    # would otherwise mean both "cleared" and "never touched".
    suggested_prompts_set: int | None = None
    # How many tags the report now carries, or None when the edit left them as they were.
    tags_set: int | None = None
    # The repository the report points at once the edit settled, read back from the stored selection
    # rather than echoed from the input. A caller that sent `repository` can compare the two: a
    # backend that dropped the field, or a later write that replaced the selection, shows as a target
    # the caller never asked for. None means the report has no target.
    repository: str | None = None
    # The report's effective title after the edit (the rewritten title, or the stored one for a
    # note/reviewer-only edit) — telemetry-only, so the edited lifecycle event can classify the report
    # (`_report_classification_props`) even when the edit didn't touch the title.
    report_title: str | None = None
    # The report's brief after the edit, read the same way as `report_title`. Feeds the edited event's
    # `has_brief` and the stale-brief quality hint.
    report_brief: str | None = None
    # Whether this edit actually rewrote the report's title or summary, and the report's running
    # total of such rewrites. A note append, a reviewer change, and a restatement of the current text
    # all leave both untouched — only a real diff to the report's content counts.
    is_content_revision: bool = False
    content_revision_count: int = 0
    # Whether the edit recorded a decision to replace the report's implementation PR. False when the
    # caller didn't ask, when the edit wasn't a content revision, or when the report is past
    # `MAX_SCOUT_CONTENT_REVISIONS`.
    supersedes_implementation: bool = False
    # True when the appended note only raised the report's corroboration count instead of landing as
    # its own entry (see `append_report_note`).
    corroboration_collapsed: bool = False
    # How many typed report-to-report links the edit wrote. Additive like `evidence_appended`, so a
    # plain count rather than the nullable "set or untouched" the replace-semantics fields carry.
    links_appended: int = 0
    # How many source issues the edit recorded that the report did not name yet. Additive like
    # `links_appended`.
    source_issues_appended: int = 0
    # How many pull requests the edit linked that the report did not link yet. Additive like
    # `links_appended`.
    pull_requests_linked: int = 0
    # Which work decisions (`actionability`, `priority`) the edit replaced. Empty when the edit set
    # none, or re-sent the decisions the report already held.
    decision_fields_set: tuple[str, ...] = ()
    warnings: tuple[EditReportWarning, ...] = ()
    quality_hints: tuple[QualityHint, ...] = ()

    @property
    def changed(self) -> bool:
        """Whether the edit actually mutated the report.

        `edit_report` is non-idempotent, so a call can restate what the report already holds — a title
        rewritten to its current value, or the charts a previous call stored. Everything an edit sets in
        motion downstream (the run tally, the work-log link, the Slack delivery, the lifecycle events)
        keys off this, so a call that changed nothing stays silent instead of telling the team their
        report moved.

        `charts_set` / `suggested_prompts_set` are checked against None, not truthiness: an edit that
        took the report's charts or prompts down reports 0, and reading that as "nothing happened"
        would keep the retraction off the run tally and out of both event streams."""
        return (
            bool(
                self.updated_fields
                or self.note_appended
                or self.reviewers_set
                or self.repository_set
                or self.evidence_appended
                or self.links_appended
                or self.source_issues_appended
                or self.pull_requests_linked
                or self.decision_fields_set
            )
            or self.charts_set is not None
            or self.metrics_set is not None
            or self.suggested_prompts_set is not None
            or self.tags_set is not None
        )


def _edit_update_text(note: str | None, evidence: Sequence[ScoutReportSignal] | None) -> str:
    """The text a note-shaped Slack update carries for an edit that left the report message alone.

    Appended evidence goes first because Slack truncates this text as one section. Thus, a long note
    cannot hide the fact that the scout added evidence. The report link gives access to all content."""
    parts = []
    if evidence:
        lines = "\n".join(f"- {signal.description}" for signal in evidence)
        parts.append(f"**New evidence**\n{lines}")
    if note is not None:
        parts.append(note)
    return "\n\n".join(parts)


def _surfaced(status: SignalReport.Status) -> bool:
    return status in (SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT)


def _trial_store(run: SignalScoutRun) -> ScoutTrialStore | None:
    from products.signals.backend.scout_harness.trial_state import (  # noqa: PLC0415 -- breaks the tools package import cycle
        ScoutTrialStore,
        is_scout_trial,
    )

    return ScoutTrialStore(run) if is_scout_trial(run) else None


def _author_trial_store(author: ReportAuthor) -> ScoutTrialStore | None:
    run = author.scout_run
    return _trial_store(run) if run is not None else None


def _reject_trial_report_links(store: ScoutTrialStore | None, links: Sequence[ReportLinkInput] | None) -> None:
    if store is not None and links:
        store.invalidate("Report links are not supported by private capture; this run cannot be compared.")
        raise InvalidScoutReportError("Report links are not supported for this run.")


def _reject_trial_source_issues(store: ScoutTrialStore | None, source_issues: Sequence[str] | None) -> None:
    # A source issue starts a public comment on the issue, which a private trial must never do.
    if store is not None and source_issues:
        store.invalidate("Source issues are not supported by private capture; this run cannot be compared.")
        raise InvalidScoutReportError("Source issues are not supported for this run.")


def _reject_trial_pull_requests(store: ScoutTrialStore | None, pull_requests: Sequence[str] | None) -> None:
    # A linked pull request can resolve the report when it merges, which a private trial must never do.
    if store is not None and pull_requests:
        store.invalidate("Pull requests are not supported by private capture; this run cannot be compared.")
        raise InvalidScoutReportError("Pull requests are not supported for this run.")


def _private_report_gateway(function: Callable[_Parameters, _Return]) -> Callable[_Parameters, _Return]:
    @wraps(function)
    def wrapped(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Return:
        run = getattr(kwargs.get("author"), "scout_run", None)
        if not isinstance(run, SignalScoutRun) or _trial_store(run) is None:
            return function(*args, **kwargs)
        with private_capture_context():
            token = create_trial_gateway_token(run)
            try:
                with private_scout_gateway(token):
                    return function(*args, **kwargs)
            finally:
                revoke_trial_gateway_token(token)

    return wrapped


def _private_report_gateway_async(
    function: Callable[_Parameters, Awaitable[_Return]],
) -> Callable[_Parameters, Awaitable[_Return]]:
    @wraps(function)
    async def wrapped(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Return:
        run = getattr(kwargs.get("author"), "scout_run", None)
        if not isinstance(run, SignalScoutRun) or _trial_store(run) is None:
            return await function(*args, **kwargs)
        with private_capture_context():
            token = await database_sync_to_async(create_trial_gateway_token, thread_sensitive=False)(run)
            try:
                with private_scout_gateway(token):
                    return await function(*args, **kwargs)
            finally:
                await database_sync_to_async(revoke_trial_gateway_token, thread_sensitive=False)(token)

    return wrapped


_ReportResult = TypeVar("_ReportResult", EmitReportResult, EditReportResult)


def _capture_quality_hints(*, team: Team, author: ReportAuthor, tool: str, hints: Sequence[QualityHint]) -> None:
    """One `signals_scout_report_quality_hint` event per matched check, so the rate of each defect is
    measurable per scout and model. Best-effort, and skipped for a private trial like the other report
    events."""
    if not hints or _author_trial_store(author) is not None:
        return
    shared_properties = {**author.event_properties(), "tool": tool}
    for hint in hints:
        try:
            posthoganalytics.capture(
                event="signals_scout_report_quality_hint",
                distinct_id=str(team.uuid),
                properties={
                    **shared_properties,
                    "check_id": hint.check_id,
                    "severity": hint.severity,
                    "field": hint.field,
                },
                groups=groups(team=team),
            )
        except Exception:
            logger.warning(
                "signals_scout: failed to capture report quality hint event",
                extra={"team_id": team.id, "check_id": hint.check_id, **author.log_extra()},
            )


def _report_scout_names(author: ReportAuthor) -> tuple[str, ...]:
    """The names a brief must not repeat: the writing scout's skill name and the name a person reads
    for it. Reads the config, so call it on a sync thread. Best-effort, since it only feeds a hint."""
    run = author.scout_run
    if run is None:
        return ()
    display_name: str | None = None
    if run.scout_config_id is not None:
        try:
            display_name = (
                SignalScoutConfig.objects.filter(team_id=run.team_id, pk=run.scout_config_id)
                .values_list("display_name", flat=True)
                .first()
            )
        except Exception:
            logger.warning("signals_scout: failed to read the scout display name", extra=author.log_extra())
    return (run.skill_name, scout_display_name(skill_name=run.skill_name, display_name=display_name))


def _repair_report_inputs(
    kwargs: dict[str, Any], *, tool: str, author: ReportAuthor, scout_names: Sequence[str] = ()
) -> tuple[QualityHint, ...]:
    result = apply_report_quality_checks(title=kwargs.get("title"), summary=kwargs.get("summary"))
    kwargs["title"], kwargs["summary"] = result.title, result.summary
    brief_hints: tuple[QualityHint, ...] = ()
    # Only a scout can send a brief, so a report a project member files is not asked for one.
    if author.scout_run is not None:
        brief = repair_report_brief(kwargs.get("brief"), is_edit=tool == "edit_report", scout_names=scout_names)
        kwargs["brief"] = brief.brief
        brief_hints = brief.hints
    prompts = repair_suggested_prompts(kwargs.get("suggested_prompts"))
    kwargs["suggested_prompts"] = prompts.prompts
    return result.hints + brief_hints + prompts.hints


def _stale_brief_hints(kwargs: dict[str, Any], result: EmitReportResult | EditReportResult) -> tuple[QualityHint, ...]:
    """The stale-brief hint, for an edit that rewrote the summary, sent no brief, and left one stored.
    Read off the result, because only the edit knows whether the summary changed."""
    if (
        isinstance(result, EditReportResult)
        and kwargs.get("brief") is None
        and "summary" in result.updated_fields
        and result.report_brief
    ):
        return (STALE_BRIEF_HINT,)
    return ()


def _error_naming_left_out_inputs(
    error: InvalidScoutReportError, hints: Sequence[QualityHint]
) -> InvalidScoutReportError | None:
    """The error to raise in place of `error` when the repair left out a suggested prompt or the brief,
    else None.

    A refused call returns no `quality_hints`, so the scout learns about the left-out input only from
    the error. This matters most for an edit whose only field was a prompt or a brief past a bound:
    after the repair it has nothing to write, and the "needs at least one of" error alone names no bound."""
    left_out_messages = [
        hint.message
        for hint in hints
        if hint.field == ReportQualityHintField.SUGGESTED_PROMPTS
        or (hint.field == ReportQualityHintField.BRIEF and hint.severity == ReportQualityHintSeverity.REPAIR)
    ]
    if not left_out_messages:
        return None
    return InvalidScoutReportError(" ".join([str(error), *left_out_messages]))


def _report_quality_checks(
    tool: str,
) -> Callable[[Callable[_Parameters, _ReportResult]], Callable[_Parameters, _ReportResult]]:
    """Repair the `title` / `summary` / `brief` / `suggested_prompts` kwargs before the tool runs, and
    return the matched checks on its result as `quality_hints`."""

    def decorator(function: Callable[_Parameters, _ReportResult]) -> Callable[_Parameters, _ReportResult]:
        @wraps(function)
        def wrapped(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _ReportResult:
            inputs = cast(dict[str, Any], kwargs)
            author = cast(ReportAuthor, kwargs["author"])
            scout_names = _report_scout_names(author) if inputs.get("brief") else ()
            hints = _repair_report_inputs(inputs, tool=tool, author=author, scout_names=scout_names)
            try:
                result = function(*args, **kwargs)
            except InvalidScoutReportError as error:
                if (prompt_error := _error_naming_left_out_inputs(error, hints)) is None:
                    raise
                raise prompt_error from error
            hints += _stale_brief_hints(inputs, result)
            _capture_quality_hints(
                team=cast(Team, kwargs["team"]), author=cast(ReportAuthor, kwargs["author"]), tool=tool, hints=hints
            )
            return replace(result, quality_hints=hints)

        return wrapped

    return decorator


def _report_quality_checks_async(
    tool: str,
) -> Callable[[Callable[_Parameters, Awaitable[_ReportResult]]], Callable[_Parameters, Awaitable[_ReportResult]]]:
    def decorator(
        function: Callable[_Parameters, Awaitable[_ReportResult]],
    ) -> Callable[_Parameters, Awaitable[_ReportResult]]:
        @wraps(function)
        async def wrapped(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _ReportResult:
            inputs = cast(dict[str, Any], kwargs)
            author = cast(ReportAuthor, kwargs["author"])
            scout_names = (
                await database_sync_to_async(_report_scout_names, thread_sensitive=False)(author)
                if inputs.get("brief")
                else ()
            )
            hints = _repair_report_inputs(inputs, tool=tool, author=author, scout_names=scout_names)
            try:
                result = await function(*args, **kwargs)
            except InvalidScoutReportError as error:
                if (prompt_error := _error_naming_left_out_inputs(error, hints)) is None:
                    raise
                raise prompt_error from error
            hints += _stale_brief_hints(inputs, result)
            if hints:
                await database_sync_to_async(_capture_quality_hints, thread_sensitive=False)(
                    team=cast(Team, kwargs["team"]), author=cast(ReportAuthor, kwargs["author"]), tool=tool, hints=hints
                )
            return replace(result, quality_hints=hints)

        return wrapped

    return decorator


def _preflight_report_emission(team: Team, run: SignalScoutRun) -> str | None:
    preflight = _preflight_emit_gates(team, run)
    if preflight != "scout_emit_disabled" or _trial_store(run) is None:
        return preflight
    if not team.organization.is_ai_data_processing_approved:
        return "ai_processing_not_approved"
    if not SignalSourceConfig.is_source_enabled(team.id, SOURCE_PRODUCT, SOURCE_TYPE):
        return "source_disabled"
    return None


def _trial_replay(report: TrialReport) -> EmitReportResult:
    return _replay_result(
        ExistingScoutReport(report_id=report.id, status=SignalReport.Status(str(report.document["status"])))
    )


def _trial_artefact(run: SignalScoutRun, kind: str, content: JsonValue) -> dict[str, JsonValue]:
    now = timezone.now().isoformat()
    return {
        "id": str(uuid.uuid4()),
        "type": kind,
        "content": content,
        "created_at": now,
        "updated_at": now,
        "actor_kind": "task",
        "actor_agent": None,
        "created_by": None,
        "task_id": str(run.task_run.task_id),
        "claim_id": None,
        "pull_request_id": None,
    }


def _trial_evidence(signals: Sequence[ScoutReportSignal], run: SignalScoutRun) -> list[dict[str, JsonValue]]:
    return [
        {
            "signal_id": signal.document_id or str(uuid.uuid4()),
            "content": signal.description,
            "source_product": "signals_scout",
            "source_type": "cross_source_issue",
            "source_id": signal.source_id,
            "weight": signal.weight,
            "timestamp": (signal.timestamp or timezone.now()).isoformat(),
            "extra": cast(dict[str, JsonValue], {**signal.extra, "skill_name": run.skill_name}),
        }
        for signal in signals
    ]


def _capture_trial_report(
    *,
    store: ScoutTrialStore,
    title: str,
    summary: str,
    signals: list[ScoutReportSignal],
    judgement: ScoutReportJudgement,
    repo_selection: RepoSelectionResult | None,
    repository_input: str | None,
    priority: PriorityAssessment | None,
    reviewers: SuggestedReviewers | None,
    charts: list[ReportChart],
    metrics: list[ReportMetric],
    suggested_prompts: list[str],
    emit_key: str,
    brief: str | None = None,
) -> EmitReportResult:
    from products.signals.backend.scout_harness.trial_state import (  # noqa: PLC0415 -- breaks the tools package import cycle
        TrialReport,
    )

    report_id = str(uuid.uuid4())
    now = timezone.now().isoformat()
    surfaced = _surfaced(judgement.status)
    document: dict[str, JsonValue] = {
        "id": report_id,
        "title": title,
        "summary": summary,
        "summary_lead": summary_lead(summary, SUMMARY_LEAD_LIMIT),
        "brief": brief or None,
        "status": str(judgement.status),
        "created_at": now,
        "updated_at": now,
        "signal_count": len(signals),
        "total_weight": sum(signal.weight for signal in signals),
        "signals_at_run": 0,
        "collapsed_note_count": 0,
        "charts": [chart.model_dump(mode="json") for chart in charts],
        "metrics": [metric.model_dump(mode="json") for metric in metrics],
        "suggested_prompts": list(suggested_prompts) if judgement.safety.choice else [],
        "priority": priority.priority.value if priority is not None and surfaced else None,
        "actionability": judgement.actionability.actionability.value,
        "already_addressed": judgement.actionability.already_addressed,
        "dismissal_reason": None,
        "dismissal_note": None,
        "repo_slug": repo_selection.repository if repo_selection is not None else None,
        "source_products": ["signals_scout"] if judgement.safety.choice else [],
        "scout_name": store.run.skill_name if judgement.safety.choice else None,
        "is_suggested_reviewer": False,
        "implementation_pr_url": None,
        "implementation_pr_state": None,
        "implementation_pr_merged": False,
        "pull_requests": [],
        "tracker_issue_url": None,
        "tracker_issue_reference": None,
        "tracker_issue_error": None,
        "work_state": "unclaimed",
        "assignee": None,
        "refund": None,
        "refund_ineligibility_reason": "no_implementation_pr",
        "billing_exempt_reason": None,
        "channel_id": None,
    }
    if not judgement.safety.choice:
        document["suppression_source"] = "safety_judge"
        document["suppression_explanation"] = judgement.safety.explanation or None
    TrialReport.apply_actionability(document, judgement.actionability)
    artefacts = [
        _trial_artefact(store.run, "note", scout_report_provenance(store.run).model_dump(mode="json")),
        _trial_artefact(
            store.run,
            "task_run",
            scout_task_run_content(store.run, str(store.run.task_run.task_id)).model_dump(mode="json"),
        ),
        _trial_artefact(store.run, "safety_judgment", judgement.safety.model_dump(mode="json")),
        _trial_artefact(store.run, "actionability_judgment", judgement.actionability.model_dump(mode="json")),
    ]
    if surfaced:
        for kind, value in (
            ("repo_selection", repo_selection),
            ("priority_judgment", priority),
            ("suggested_reviewers", reviewers),
        ):
            if value is not None:
                artefacts.append(_trial_artefact(store.run, kind, value.model_dump(mode="json")))
    document["artefact_count"] = len(artefacts)
    payload: dict[str, JsonValue] = {
        "title": title,
        "summary": summary,
        "evidence": [{"description": signal.description, "source_id": signal.source_id} for signal in signals],
        "actionability": judgement.actionability.actionability.value,
        "actionability_explanation": judgement.actionability.explanation,
        "already_addressed": judgement.actionability.already_addressed,
        "repository": repository_input,
        "priority": priority.priority.value if priority is not None else None,
        "priority_explanation": priority.explanation if priority is not None else None,
        "suggested_reviewers": reviewers.model_dump(mode="json") if reviewers is not None else None,
        "charts": [chart.model_dump(mode="json") for chart in charts],
        "metrics": [metric.model_dump(mode="json") for metric in metrics],
        "suggested_prompts": list(suggested_prompts),
    }
    captured = store.capture_report(
        TrialReport(
            id=report_id,
            document=document,
            payload=payload,
            evidence=_trial_evidence(signals, store.run) if judgement.safety.choice else [],
            artefacts=artefacts,
        ),
        idempotency_key=emit_key,
    )
    return _trial_replay(captured.report) if captured.idempotent_replay else _emit_result(captured.report.id, judgement)


def _trial_report_for_edit(store: ScoutTrialStore, report_id: str) -> TrialReport:
    from products.signals.backend.scout_harness.trial_state import (  # noqa: PLC0415 -- breaks the tools package import cycle
        TrialReport,
    )

    report = store.get_report(report_id)
    if report is not None:
        return report
    snapshot = get_scout_report_capture_snapshot(team_id=store.run.team_id, report_id=report_id)
    if snapshot is None:
        raise InvalidScoutReportError(f"report {report_id} not found for team {store.run.team_id}")
    revision_count = snapshot.pop("content_revision_count", 0)
    corroboration_count = snapshot.pop("corroboration_count", 0)
    return TrialReport(
        id=report_id,
        source_report_id=report_id,
        document=snapshot,
        content_revision_count=revision_count if isinstance(revision_count, int) else 0,
        corroboration_count=corroboration_count if isinstance(corroboration_count, int) else 0,
    )


def _capture_trial_edit(
    *,
    store: ScoutTrialStore,
    report_id: str,
    title: str | None,
    summary: str | None,
    append_note: str | None,
    append_evidence: list[ScoutReportSignal] | None,
    reviewers: SuggestedReviewers | None,
    repository: str | None,
    charts: list[ReportChart] | None,
    metrics: list[ReportMetric] | None,
    suggested_prompts: list[str] | None,
    supersedes_implementation: bool,
    corroboration_only: bool,
    actionability: ActionabilityAssessment | None,
    priority: PriorityAssessment | None,
    brief: str | None = None,
) -> EditReportResult:
    if supersedes_implementation:
        store.invalidate("Implementation replacement is not supported by private trials.")
        raise InvalidScoutReportError("Implementation replacement is not supported for this run.")
    original = _trial_report_for_edit(store, report_id)
    source_selection = persisted_repo_selection(report_id) if original.source_report_id else None
    source_decisions = (
        get_scout_report_decision_contents(team_id=store.run.team_id, report_id=report_id)
        if original.source_report_id and (actionability is not None or priority is not None)
        else {}
    )
    connected_repos = _connected_repositories(store.run.team_id) if title is not None or summary is not None else []

    def change(report: TrialReport) -> EditReportResult:
        document = report.document
        count = document.get("signal_count", 0)
        signal_count = count if isinstance(count, int) else 0
        if report.source_report_id:
            signal_count = (get_scout_report_signal_count(team_id=store.run.team_id, report_id=report_id) or 0) + len(
                report.evidence
            )
        if signal_count + len(append_evidence or []) > MAX_REPORT_SIGNALS:
            raise InvalidScoutReportError(f"appending evidence exceeds the {MAX_REPORT_SIGNALS} cap")
        report.edits.append(
            {
                "title": title,
                "summary": summary,
                "brief": brief,
                "append_note": append_note,
                "append_evidence": [
                    {"description": signal.description, "source_id": signal.source_id}
                    for signal in append_evidence or []
                ],
                "suggested_reviewers": reviewers.model_dump(mode="json") if reviewers is not None else None,
                "repository": repository,
                "charts": [chart.model_dump(mode="json") for chart in charts] if charts is not None else None,
                "metrics": [metric.model_dump(mode="json") for metric in metrics] if metrics is not None else None,
                "suggested_prompts": list(suggested_prompts) if suggested_prompts is not None else None,
                "supersedes_implementation": supersedes_implementation,
                "corroboration_only": corroboration_only,
                "actionability": actionability.actionability.value if actionability is not None else None,
                "actionability_explanation": actionability.explanation if actionability is not None else None,
                "already_addressed": actionability.already_addressed if actionability is not None else None,
                "priority": priority.priority.value if priority is not None else None,
                "priority_explanation": priority.explanation if priority is not None else None,
            }
        )
        updated_fields = []
        old_artefact_count = len(report.artefacts)
        for name, value in (("title", title), ("summary", summary)):
            if value is not None and value != document.get(name):
                report.artefacts.append(
                    _trial_artefact(
                        store.run, f"{name}_change", {f"old_{name}": document.get(name), f"new_{name}": value}
                    )
                )
                document[name] = value
                updated_fields.append(name)
        if "summary" in updated_fields:
            document["summary_lead"] = summary_lead(summary, SUMMARY_LEAD_LIMIT)
        supersede = False
        content_fields = list(updated_fields)
        if content_fields:
            report.content_revision_count += 1
            report.artefacts.append(
                _trial_artefact(
                    store.run,
                    "implementation_decision",
                    {
                        "supersede": False,
                        "reason": "Scout revised the report content without requesting implementation replacement.",
                        "targets": [],
                        "content_revision_count": report.content_revision_count,
                        "blocked_reason": None,
                    },
                )
            )
        if brief is not None and (brief or None) != document.get("brief"):
            document["brief"] = brief or None
            updated_fields.append("brief")
        collapsed = False
        if append_note is not None:
            collapsed = corroboration_only and report.corroboration_count >= MAX_SCOUT_REPORT_NOTES
            report.corroboration_count += int(corroboration_only)
            document["collapsed_note_count"] = max(0, report.corroboration_count - MAX_SCOUT_REPORT_NOTES)
            if not collapsed:
                report.artefacts.append(
                    _trial_artefact(store.run, "note", {"note": append_note, "author": store.run.skill_name})
                )
        if append_evidence:
            report.evidence.extend(_trial_evidence(append_evidence, store.run))
            document["signal_count"] = signal_count + len(append_evidence)
            weight = document.get("total_weight", 0)
            document["total_weight"] = (weight if isinstance(weight, (float, int)) else 0) + sum(
                signal.weight for signal in append_evidence
            )
        reviewers_set = reviewers is not None
        if reviewers is not None:
            report.artefacts.append(
                _trial_artefact(store.run, "suggested_reviewers", reviewers.model_dump(mode="json"))
            )
        selection = next(
            (
                RepoSelectionResult.model_validate(artefact["content"])
                for artefact in reversed(report.artefacts)
                if artefact["type"] == "repo_selection"
            ),
            source_selection,
        )
        requested_selection = (
            RepoSelectionResult(
                repository=None if repository == NO_REPO else repository, reason=SCOUT_REPOSITORY_REASON
            )
            if repository is not None
            else None
        )
        repository_set = requested_selection is not None and requested_selection != selection
        if repository_set:
            selection = requested_selection
        elif content_fields and selection is not None and not selection.autostart_eligible and selection.repository:
            linked = extract_linked_repo(
                f"{document.get('title') or ''}\n{document.get('summary') or ''}", connected_repos
            )
            if linked is not None and linked != selection.repository:
                selection = RepoSelectionResult(
                    repository=linked, reason=INFERRED_REPOSITORY_REASON, autostart_eligible=False
                )
                repository_set = True
        if repository_set and selection is not None:
            document["repo_slug"] = selection.repository
            report.artefacts.append(_trial_artefact(store.run, "repo_selection", selection.model_dump(mode="json")))
        decision_fields_set: list[str] = []
        assessment: ActionabilityAssessment | PriorityAssessment | None
        for field, assessment in (("actionability", actionability), ("priority", priority)):
            if assessment is None:
                continue
            kind = f"{field}_judgment"
            previous = next(
                (artefact["content"] for artefact in reversed(report.artefacts) if artefact["type"] == kind),
                source_decisions.get(kind),
            )
            try:
                previous_assessment = type(assessment).model_validate(previous) if previous is not None else None
            except ValidationError:
                previous_assessment = None
            if assessment == previous_assessment:
                continue
            content = assessment.model_dump(mode="json")
            report.artefacts.append(_trial_artefact(store.run, kind, content))
            if isinstance(assessment, ActionabilityAssessment):
                report.apply_actionability(document, assessment)
                addressed = "already addressed" if assessment.already_addressed else "not yet addressed"
                note = f"Set actionability: {assessment.actionability.value} ({addressed})"
            else:
                document["priority"] = assessment.priority.value
                note = f"Set priority: {assessment.priority.value}"
            report.artefacts.append(_trial_artefact(store.run, "note", {"note": note, "author": store.run.skill_name}))
            decision_fields_set.append(field)
        charts_set = metrics_set = prompts_set = None
        for name, values in (
            ("charts", [chart.model_dump(mode="json") for chart in charts] if charts is not None else None),
            ("metrics", [metric.model_dump(mode="json") for metric in metrics] if metrics is not None else None),
            ("suggested_prompts", suggested_prompts),
        ):
            if values is not None and values != document.get(name):
                document[name] = cast(JsonValue, values)
                if name == "charts":
                    charts_set = len(values)
                elif name == "metrics":
                    metrics_set = len(values)
                else:
                    prompts_set = len(values)
        final_repository = document.get("repo_slug")
        final_title = document.get("title")
        final_brief = document.get("brief")
        result = EditReportResult(
            report_id=report_id,
            updated_fields=updated_fields,
            note_appended=append_note is not None,
            reviewers_set=reviewers_set,
            repository_set=repository_set,
            evidence_appended=len(append_evidence or []),
            charts_set=charts_set,
            metrics_set=metrics_set,
            suggested_prompts_set=prompts_set,
            repository=final_repository if isinstance(final_repository, str) else None,
            report_title=final_title if isinstance(final_title, str) else None,
            report_brief=final_brief if isinstance(final_brief, str) else None,
            is_content_revision=bool(content_fields),
            content_revision_count=report.content_revision_count,
            supersedes_implementation=supersede,
            corroboration_collapsed=collapsed,
            decision_fields_set=tuple(decision_fields_set),
        )
        if result.changed:
            # Production moves `updated_at` only when it saves report content. Notes, reviewers and a
            # repository change are artefacts only, so they must not reorder the private inbox either.
            if (
                updated_fields
                or append_evidence
                or charts_set is not None
                or metrics_set is not None
                or prompts_set is not None
            ):
                document["updated_at"] = timezone.now().isoformat()
            if not any(artefact["type"] == "task_run" for artefact in report.artefacts):
                report.artefacts.append(
                    _trial_artefact(
                        store.run,
                        "task_run",
                        scout_task_run_content(store.run, str(store.run.task_run.task_id)).model_dump(mode="json"),
                    )
                )
        artefact_count = document.get("artefact_count", 0)
        document["artefact_count"] = (
            (artefact_count if isinstance(artefact_count, int) else 0) + len(report.artefacts) - old_artefact_count
        )
        return result

    return store.edit_report(report_id, change, original=original)


def _build_signals(evidence: list[ReportEvidence]) -> list[ScoutReportSignal]:
    return [
        ScoutReportSignal(description=e.description, source_id=e.source_id, weight=SCOUT_SIGNAL_WEIGHT)
        for e in evidence
    ]


def _build_actionability(*, explanation: str, choice: str, already_addressed: bool) -> ActionabilityAssessment:
    try:
        actionability_choice = ActionabilityChoice(choice)
    except ValueError:
        valid = ", ".join(c.value for c in ActionabilityChoice)
        raise InvalidScoutReportError(f"actionability must be one of [{valid}], got {choice!r}")
    return ActionabilityAssessment(
        explanation=explanation, actionability=actionability_choice, already_addressed=already_addressed
    )


def _build_edit_actionability(
    *, choice: str | None, explanation: str | None, already_addressed: bool | None
) -> ActionabilityAssessment | None:
    """The replacement `actionability_judgment` for an edit, or None to leave the stored one alone.

    The three fields replace the judgment as one unit, so a scout restates the whole call rather than
    patching one part of a judgment it may never have read."""
    if choice is None and explanation is None and already_addressed is None:
        return None
    if choice is None or not explanation or not explanation.strip():
        raise InvalidScoutReportError(
            "actionability and actionability_explanation are required together when you change the "
            "report's actionability or already_addressed"
        )
    return _build_actionability(explanation=explanation, choice=choice, already_addressed=bool(already_addressed))


def _build_edit_priority(priority: str | None, explanation: str | None) -> PriorityAssessment | None:
    if priority is None and explanation is not None:
        raise InvalidScoutReportError("priority is required when priority_explanation is set")
    return _build_priority(priority, explanation)


def _decision_explanations(
    actionability: ActionabilityAssessment | None, priority: PriorityAssessment | None
) -> list[str]:
    return [decision.explanation for decision in (actionability, priority) if decision is not None]


def _supersede_warning(*, updated_fields: list[str], content_revision_count: int) -> EditReportWarning:
    """Why a `supersedes_implementation` request recorded no replacement, for an edit that still landed."""
    if not updated_fields:
        message = "Not applied: it only applies alongside a title or summary that changes."
    elif content_revision_count > MAX_SCOUT_CONTENT_REVISIONS:
        message = (
            f"Not applied: only a report's first {MAX_SCOUT_CONTENT_REVISIONS} content revisions can replace "
            "its pull request. The rewrite was saved."
        )
    else:
        message = (
            "Not applied: the report has no open automated pull request to replace. The rewrite was saved, "
            "and autostart reads the new content when it opens a pull request."
        )
    return EditReportWarning(field="supersedes_implementation", message=message)


def _validate_emit_inputs(title: str, summary: str, evidence: list[ReportEvidence]) -> None:
    if not title or not title.strip():
        raise InvalidScoutReportError("title must not be empty")
    if len(title) > MAX_REPORT_TITLE_LENGTH:
        raise InvalidScoutReportError(f"title exceeds {MAX_REPORT_TITLE_LENGTH} chars ({len(title)})")
    if len(summary) > MAX_REPORT_SUMMARY_LENGTH:
        raise InvalidScoutReportError(f"summary exceeds {MAX_REPORT_SUMMARY_LENGTH} chars ({len(summary)})")
    if not evidence:
        raise InvalidScoutReportError("emit_report needs at least one piece of evidence")
    # Enforce the service's evidence cap here, before the expensive safety-judge LLM call below — an
    # oversized report would otherwise pay for the judge only to be rejected by `create_scout_report`.
    if len(evidence) > MAX_REPORT_SIGNALS:
        raise InvalidScoutReportError(
            f"emit_report accepts at most {MAX_REPORT_SIGNALS} evidence items ({len(evidence)})"
        )
    for item in evidence:
        if len(item.description) > MAX_EVIDENCE_DESCRIPTION_LENGTH:
            raise InvalidScoutReportError(
                f"evidence description exceeds {MAX_EVIDENCE_DESCRIPTION_LENGTH} chars ({len(item.description)})"
            )


def _build_charts(charts: list[ReportChartInput] | None) -> list[ReportChart]:
    """Turn the scout's chart inputs into the validated charts stored on the report.

    Runs before the safety judge so a malformed chart fails the call outright instead of paying for
    the judge and then rolling back mid-persist. Duplicate `chart_id`s are rejected because the set
    is what the report will show, and two charts under one id make a summary reference ambiguous.
    """
    if not charts:
        return []
    built: list[ReportChart] = []
    for chart in charts:
        try:
            content = ReportChart(
                chart_id=chart.chart_id,
                title=chart.title,
                query=chart.query,
                caption=chart.caption,
                size=chart.size,
            )
        except ValidationError as exc:
            raise InvalidScoutReportError(f"invalid chart {chart.chart_id!r}: {exc}")
        built.append(content)
    # Whole-set checks (count, combined query size, id uniqueness) live in the shared validator.
    if batch_error := chart_batch_error(built):
        raise InvalidScoutReportError(batch_error)
    return built


def _build_edit_charts(charts: list[ReportChartInput] | None) -> list[ReportChart] | None:
    """The charts an edit should write, or None when the edit supplied no `charts` at all.

    An edit has a third state emit does not: leaving the report's existing charts alone. So `None`
    (the field omitted, or sent as null) means "don't touch them", while an explicit empty list is a
    real instruction to clear them — the same way an empty `summary` would be a real rewrite rather
    than a no-op. `_build_charts` collapses both to `[]` because emit only ever authors a fresh set,
    which is why the distinction is drawn here instead of widening that contract.
    """
    if charts is None:
        return None
    return _build_charts(charts)


def _build_links(links: list[ReportLinkInput] | None) -> list[ReportLink]:
    """Turn the caller's links into content models, rejecting an unknown kind or a malformed id.

    Pure and cheap, so a scout that named a kind wrong fails before the emit or edit spends a judge call.
    The invariants that need the database (a live target in this team, no cycle) are checked at the
    write, in `SignalReportArtefact.add_log`.
    """
    if not links:
        return []
    if len(links) > MAX_REPORT_LINKS_PER_WRITE:
        raise InvalidScoutReportError(
            f"a report write accepts at most {MAX_REPORT_LINKS_PER_WRITE} links ({len(links)})"
        )
    built: list[ReportLink] = []
    for link in links:
        try:
            kind = ReportLinkKind(link.kind)
        except ValueError:
            valid = ", ".join(choice.value for choice in ReportLinkKind)
            raise InvalidScoutReportError(f"unknown link kind {link.kind!r}; one of: {valid}")
        try:
            built.append(ReportLink(kind=kind, report_id=link.report_id, reason=link.reason))
        except ValidationError as err:
            raise InvalidScoutReportError(f"invalid link to {link.report_id!r}: {err}")
    return built


def _build_source_issues(source_issues: list[str] | None) -> list[SourceIssue]:
    """Turn the caller's issue URLs into normalized `SourceIssue`s, rejecting anything but a GitHub issue.

    Pure and cheap, so a malformed URL fails before the emit or edit spends a judge call.
    """
    if not source_issues:
        return []
    if len(source_issues) > MAX_SOURCE_ISSUES_PER_WRITE:
        raise InvalidScoutReportError(
            f"a report write accepts at most {MAX_SOURCE_ISSUES_PER_WRITE} source issues ({len(source_issues)})"
        )
    built: list[SourceIssue] = []
    for url in source_issues:
        issue = parse_source_issue_url(url)
        if issue is None:
            raise InvalidScoutReportError(
                f"source issue {url!r} is not a GitHub issue URL; use https://github.com/<owner>/<repo>/issues/<number>"
            )
        if issue not in built:
            built.append(issue)
    return built


def _build_pull_requests(pull_requests: list[str] | None) -> list[str]:
    """Check the caller's pull request URLs and drop repeats of one pull request, keeping the first URL.

    Pure and cheap, so a malformed URL fails before the edit spends a judge call or a GitHub call.
    """
    if not pull_requests:
        return []
    if len(pull_requests) > MAX_PULL_REQUESTS_PER_WRITE:
        raise InvalidScoutReportError(
            f"a report write accepts at most {MAX_PULL_REQUESTS_PER_WRITE} pull requests ({len(pull_requests)})"
        )
    built: dict[tuple[str, int], str] = {}
    for url in pull_requests:
        parsed = GitHubIntegrationBase.parse_pull_request_url(url)
        if parsed is None or parsed.number <= 0:
            raise InvalidScoutReportError(
                f"pull request {url!r} is not a GitHub pull request URL; use https://github.com/<owner>/<repo>/pull/<number>"
            )
        built.setdefault((parsed.repository.lower(), parsed.number), url)
    return list(built.values())


def _decided_repository_after_edit(report_id: str, repository: str | None) -> str | None:
    """The repository a pull request link is checked against, or None when the report has none decided.

    A link checked against an inferred target could resolve a report that a later rewrite repoints, so
    only a decision counts. Naming `repository` in the same edit gives the link a target no rewrite moves.
    """
    if repository == NO_REPO:
        return None
    if repository is not None:
        return repository
    return decided_report_repository(report_id)


def _build_metrics(metrics: list[ReportMetricInput] | None) -> list[ReportMetric]:
    if not metrics:
        return []
    built: list[ReportMetric] = []
    for metric in metrics:
        try:
            built.append(
                ReportMetric.model_validate(
                    {
                        "metric_id": metric.metric_id,
                        "title": metric.title,
                        "kind": metric.kind,
                        "role": metric.role,
                        "value": metric.value,
                        "value_at": metric.value_at,
                        "series": metric.series,
                        "value_format": metric.value_format,
                        "unit": metric.unit,
                        "query": metric.query,
                        "caption": metric.caption,
                        "comparison": (
                            {"value": metric.comparison.value, "label": metric.comparison.label}
                            if metric.comparison is not None
                            else None
                        ),
                    }
                )
            )
        except ValidationError as exc:
            raise InvalidScoutReportError(f"invalid metric {metric.metric_id!r}: {exc}")
    if batch_error := metric_batch_error(built):
        raise InvalidScoutReportError(batch_error)
    return built


def _build_edit_metrics(metrics: list[ReportMetricInput] | None) -> list[ReportMetric] | None:
    if metrics is None:
        return None
    return _build_metrics(metrics)


def _allowed_metrics(team: Team, metrics: list[ReportMetricInput] | None) -> list[ReportMetricInput] | None:
    """Drop the authored metrics while the organization is not opted in to report metrics.

    `None` is the answer because it is the shape both write paths already read as "this call names no
    metrics", so the gate never disturbs the preserve/clear/replace contract. An empty list passes
    through: it carries no definition to gate, and an organization that lost the flag must still be
    able to take an old metric down.
    """
    if not metrics or organization_report_metrics_enabled(team.organization_id):
        return metrics
    logger.info(
        "signals_scout: dropped report metrics because the organization is not opted in",
        extra={"team_id": team.id, "count": len(metrics)},
    )
    return None


def _build_suggested_prompts(suggested_prompts: list[str] | None) -> list[str]:
    """Trim the scout's suggested prompts and refuse a set the report can't carry.

    Runs before the safety judge, like `_build_charts`, so a set past its bounds fails the call
    outright instead of paying for the judge and then rolling back mid-persist.
    The report tools leave out a prompt past a bound before this runs (`repair_suggested_prompts`),
    so this refuses only a caller that does not go through them.
    """
    if not suggested_prompts:
        return []
    prompts = normalize_suggested_prompts(suggested_prompts)
    if batch_error := suggested_prompts_batch_error(prompts):
        raise InvalidScoutReportError(batch_error)
    return prompts


def _build_edit_suggested_prompts(suggested_prompts: list[str] | None) -> list[str] | None:
    """The suggested prompts an edit should write, or None when the edit supplied none at all.

    The same third state `_build_edit_charts` draws: None leaves the report's prompts alone, while
    an explicit empty list takes them down. Collapsing the two would make a suggestion unretractable
    once written, since every clear would read as "the scout didn't mention them".
    """
    if suggested_prompts is None:
        return None
    return _build_suggested_prompts(suggested_prompts)


def _build_tags(tags: list[str] | None) -> list[str] | None:
    """Normalize the scout's tags before the judge, so a bad tag fails before any LLM call or write.

    None means the scout left the field out, which keeps the report's tags on an edit.
    """
    if tags is None:
        return None
    try:
        return normalize_report_tags(tags)
    except ValueError as err:
        raise InvalidScoutReportError(str(err))


def _normalize_repository(repository: str | None) -> str | None:
    """Validate + normalize the scout's `repository` input. `None` / the `NO_REPO` sentinel pass through;
    an explicit value is lowercased and format-checked as `owner/repo`. Raises `InvalidScoutReportError`
    on a malformed value. Pure and cheap — called before the safety judge so a bad explicit repo fails
    fast (rather than after paying for the judge), and reused by the resolver so the parsing lives once.

    The shape gate is `repo_corrections.sanitized_repository`, shared with every other path that renders
    a stored repository, because the safety judge does not read this field and the stored selection is
    rendered verbatim into the autonomous implementation task's description. That gate rejects
    whitespace and caps the length, so the value cannot carry free prose past the `owner/repo` it
    names."""
    if repository is None or repository == NO_REPO:
        return repository
    normalized = sanitized_repository(repository)
    if normalized is None:
        raise InvalidScoutReportError("repository must be in 'owner/repo' format (or the NO_REPO sentinel)")
    return normalized


SOURCE_ISSUE_ALREADY_REPORTED_REASON = "source_issue_already_reported"


def _source_issue_already_reported_result(issue: SourceIssue, existing: ExistingScoutReport) -> EmitReportResult:
    """What a filing for an issue that an open report already names returns: that report, and no new one."""
    logger.info(
        "signals_scout.emit_report: source issue already reported",
        extra={"skipped_reason": SOURCE_ISSUE_ALREADY_REPORTED_REASON, "report_id": existing.report_id},
    )
    return EmitReportResult(
        report_id=existing.report_id,
        status=existing.status,
        emitted=False,
        skipped_reason=SOURCE_ISSUE_ALREADY_REPORTED_REASON,
        safety_explanation=None,
        remediation=(
            f"Report {existing.report_id} already covers {issue.url}. Add your findings to that report with "
            "edit_report. File a separate report only for separate work, with a follow_up_of, part_of, "
            "depends_on or recurrence_of link to that report."
        ),
    )


def _source_issue_refusal(
    team_id: int, source_issues: Sequence[SourceIssue], links: Sequence[ReportLink]
) -> EmitReportResult | None:
    """Refuse a filing whose issue an open report already names, before the judge is paid for.

    This read takes no lock. `create_scout_report` checks again under a lock, which is what stops two
    concurrent filings for one issue."""
    if not source_issues:
        return None
    reported = reported_source_issue(team_id=team_id, issues=source_issues, links=links)
    if reported is None:
        return None
    issue, report = reported
    return _source_issue_already_reported_result(
        issue, ExistingScoutReport(report_id=str(report.id), status=SignalReport.Status(report.status))
    )


def _gate_skip_result(preflight: str) -> EmitReportResult:
    logger.warning("signals_scout.emit_report: skipped %s", preflight, extra={"skipped_reason": preflight})
    return EmitReportResult(
        report_id=None,
        status=None,
        emitted=False,
        skipped_reason=preflight,
        safety_explanation=None,
        remediation=remediation_for_skip(preflight),
    )


def _emit_idempotency_key(
    *, author: ReportAuthor, supplied: str | None, title: str, summary: str, evidence: list[ReportEvidence]
) -> str:
    """The first report's project key, otherwise scoped to the author (for a scout, the authoring run).

    A supplied key is the caller's own name for the emission, so a retry that rewords the report still
    resolves to the first one. Without a key the report's identity is the key, which still covers the
    case the barrier exists for: an emission times out at a proxy while the server keeps working, and
    the scout sends the same call again. Identity is the title, the summary, and the evidence, not the
    routing around them — a resend that only adds `suggested_reviewers` is the same report, and belongs
    on `edit_report`. Other scouts stay run-scoped so a later run can report a finding nothing fixed."""
    if author.scout_run is not None and author.scout_run.skill_name == FIRST_REPORT_SCOUT:
        return first_report_idempotency_key(author.scout_run.team_id)
    if supplied is not None:
        key = supplied.strip()
        if not key:
            raise InvalidScoutReportError("idempotency_key must not be blank")
        if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise InvalidScoutReportError(f"idempotency_key must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters")
        return f"{author.idempotency_scope}:key:{key}"
    content = json.dumps(
        [title, summary, [[item.source_id, item.description] for item in evidence]], separators=(",", ":")
    )
    return f"{author.idempotency_scope}:auto:{hashlib.sha256(content.encode()).hexdigest()}"


def _replay_result(existing: ExistingScoutReport) -> EmitReportResult:
    """What a retried emission returns: the first report, at the status it holds now. No
    `safety_explanation` — the judge ran on the call that authored it, not on this one."""
    return EmitReportResult(
        report_id=existing.report_id,
        status=existing.status,
        emitted=_surfaced(existing.status),
        skipped_reason=None,
        safety_explanation=None,
        idempotent_replay=True,
    )


def _emit_result(persisted_report_id: str, judgement: ScoutReportJudgement) -> EmitReportResult:
    return EmitReportResult(
        report_id=persisted_report_id,
        status=judgement.status,
        emitted=_surfaced(judgement.status),
        skipped_reason=None,
        safety_explanation=judgement.safety.explanation,
    )


def _build_priority(priority: str | None, explanation: str | None) -> PriorityAssessment | None:
    """Build the `priority_judgment` artefact content from scout-supplied inputs, or None to omit it.

    Autostart needs a priority, so omitting it (or actionability != immediately_actionable) just means
    the report lands without a draft PR. When a priority is given, an explanation is required."""
    if priority is None:
        return None
    try:
        priority_level = Priority(priority)
    except ValueError:
        valid = ", ".join(p.value for p in Priority)
        raise InvalidScoutReportError(f"priority must be one of [{valid}], got {priority!r}")
    if not explanation or not explanation.strip():
        raise InvalidScoutReportError("priority_explanation is required when priority is set")
    return PriorityAssessment(priority=priority_level, explanation=explanation)


def _owner_identities(team: Team, skill_name: str) -> ReviewerIdentitySet:
    """The running scout's owners, for stamping reviewer provenance.

    Owners come from `LLMSkillOwner`. Both identities are collected because an owner with no linked
    GitHub account is a routable reviewer too, and the stamp has to recognize them however the
    scout named them. Used to mark, not to inject: routing is the scout's call (see
    `_build_suggested_reviewers`)."""
    owner_uuids = resolve_skill_owner_user_uuids(team, skill_name)
    if not owner_uuids:
        return ReviewerIdentitySet.empty()
    uuid_to_login = get_org_member_github_logins_by_user_uuid(team.id, owner_uuids)
    return ReviewerIdentitySet(
        user_uuids=frozenset(str(u) for u in owner_uuids),
        # already lowercased by the resolver
        github_logins=frozenset(login for login in uuid_to_login.values() if login),
    )


def _emit_reviewer_outcome(suggested_reviewers: list[ReviewerInput] | None) -> str:
    """How the scout answered the reviewer field on emit, for reviewer telemetry. Emit takes no
    explicit outcome, so an omitted field and an explicit empty list are kept apart."""
    if suggested_reviewers is None:
        return "omitted"
    return "selected" if suggested_reviewers else "empty"


def _build_suggested_reviewers(
    team: Team,
    reviewers: list[ReviewerInput] | None,
    *,
    skill_name: str | None = None,
) -> SuggestedReviewers | None:
    """Resolve reviewer entries to a canonical, deduped `suggested_reviewers` artefact, or None to
    omit it.

    Each scout-supplied entry identifies a reviewer by `github_login`, `user_uuid`, or both —
    mirroring the inbox `SuggestedReviewerEntryWriteSerializer`. A reviewer is a PostHog user, so a
    `user_uuid` only has to name an org member of this team: a member who never connected GitHub is
    stored by uuid with a null login and routes like anyone else. A supplied login is stored
    alongside the uuid of the org member it names, so the entry keeps routing if they later unlink
    GitHub. Resolution is fail-loud: a `user_uuid` that isn't an org member of this team raises
    `InvalidScoutReportError` rather than silently dropping the reviewer, since a quietly-lost
    reviewer is what leaves a report routed to no one.

    **The scout owns routing.** Owners are *not* injected here — they're surfaced to the scout as
    context (the run prompt's skill-owners line) so it can decide, and a skill body that says "route
    to X" or "don't route to me" is honoured because nothing overrides the scout's picks. When the
    scout picks no one, the report routes to no one; when it picks someone, that's the routing.

    **Owner provenance (an identity guardrail, not a routing one).** With a `skill_name`, a picked
    reviewer whose login is a current skill owner is stamped `is_skill_owner=True`. This never changes
    *who* reviews — it only marks the entry so autostart can't mint its session under that login
    (`_resolve_autostart_assignee`). A scout is steered by its editor-controlled skill body, so a pick
    that happens to match an owner is not independent commit-authorship evidence; without the stamp a
    skill editor could name a privileged member as owner, steer the scout to pick that login, and have
    the implementation agent run as them. The owner still routes the report (they stay in the
    artefact); they just can't be the runner.

    Does DB reads (UUID + owner resolution), so callers on the async path must bridge it off the event
    loop."""
    if not reviewers:
        return None

    # Cap the input list *before* resolving — otherwise a malformed call with hundreds of uuid
    # entries would fire one unbounded `IN` query (parameter/timeout risk) just to be rejected
    # afterwards. The DRF ListField enforces the same bound at the API boundary; this guards the
    # direct callers too.
    if len(reviewers) > MAX_SUGGESTED_REVIEWERS:
        raise InvalidScoutReportError(f"at most {MAX_SUGGESTED_REVIEWERS} suggested reviewers, got {len(reviewers)}")

    for entry in reviewers:
        has_login = bool(entry.github_login and entry.github_login.strip())
        if not has_login and not entry.user_uuid:
            raise InvalidScoutReportError("each suggested reviewer needs a github_login or a user_uuid")

    uuids_to_resolve = [str(entry.user_uuid) for entry in reviewers if entry.user_uuid]
    uuid_to_user = resolve_org_users_by_uuid(team.id, uuids_to_resolve) if uuids_to_resolve else {}
    logins_to_resolve = {
        (entry.github_login or "").strip().lower()
        for entry in reviewers
        if not entry.user_uuid and (entry.github_login or "").strip()
    }
    login_to_user = resolve_org_github_login_to_users(team.id, logins_to_resolve) if logins_to_resolve else {}

    scout_entries: list[SuggestedReviewerEntry] = []
    for entry in reviewers:
        if entry.user_uuid:
            member = uuid_to_user.get(str(entry.user_uuid))
            if member is None:
                raise InvalidScoutReportError(f"user_uuid '{entry.user_uuid}' is not an org member of this team")
            user_uuid: str | None = str(member.uuid)
            member_login = member.get_github_login()
            login: str | None = member_login.lower() if member_login else None
        else:
            login = (entry.github_login or "").strip().lower() or None
            if not login:
                raise InvalidScoutReportError("github_login resolved to empty after normalization")
            member = login_to_user.get(login)
            user_uuid = str(member.uuid) if member is not None else None
        reason = entry.reason.strip() if entry.reason and entry.reason.strip() else None
        scout_entries.append(SuggestedReviewerEntry(github_login=login, user_uuid=user_uuid, reason=reason))

    # Dedupe by identity (a login and its owner's uuid are the same person), preserving the scout's
    # order — there's no reordering, so the scout's ranking is the routing order.
    entries_by_identity: dict[str, SuggestedReviewerEntry] = {}
    for scout_entry in scout_entries:
        entries_by_identity.setdefault(scout_entry.github_login or f"user:{scout_entry.user_uuid}", scout_entry)
    entries = list(entries_by_identity.values())[:MAX_SUGGESTED_REVIEWERS]

    if not entries:
        return None
    # Stamp owner provenance on picks that match a current owner (see `_stamp_owner_provenance`).
    return _stamp_owner_provenance(team, SuggestedReviewers(root=entries), skill_name=skill_name)


def _stamp_owner_provenance(team: Team, reviewers: SuggestedReviewers, *, skill_name: str | None) -> SuggestedReviewers:
    """Stamp `is_skill_owner` and `source_skill` on the entries, from the live owner set.

    Recomputed on every call, in both directions: a fresh owner gets the stamp and a former owner
    picked as a plain reviewer loses it (a stale True would keep excluding them from autostart
    identity). This marks identity eligibility only; it never adds, removes, or reorders a reviewer.
    Applied at build time AND re-applied at the write inside `_do_edit_report`'s transaction — the
    safety-judge call sits between the two, and autostart trusts the stored stamp, so an owner added
    during that wait must not slip through as an identity candidate.

    `source_skill` names the writing scout on every entry, committing the provenance atomically with
    the pick: autostart's live owner exclusion also resolves the touching scouts from the run's
    edit/emit tallies, but those writes are best-effort — a lost tally must not lose the exclusion.
    """
    owners = _owner_identities(team, skill_name) if skill_name else ReviewerIdentitySet.empty()
    entries = [
        # model_copy keeps every other field (name, commit evidence) exactly as the entry carries it.
        e.model_copy(
            update={
                "is_skill_owner": owners.covers(user_uuid=e.user_uuid, github_login=e.github_login),
                "source_skill": skill_name or None,
            }
        )
        for e in reviewers.root
    ]
    return SuggestedReviewers(root=entries)


def _with_source_issue_authors(
    reviewers: SuggestedReviewers | None, authors: Sequence[SuggestedReviewerEntry]
) -> SuggestedReviewers | None:
    """The scout's picks, then the source issue authors it did not pick, within the reviewer cap.

    The person who filed the issue a report is about is evidence for routing, so the report reaches
    them even when the scout leaves them out. The scout's order stays the routing order, and a scout
    that fills the cap keeps its whole list.
    """
    picks = tuple(reviewers.root) if reviewers is not None else ()
    added = [entry for entry in authors if not contains_reviewer(picks, entry)]
    if not added:
        return reviewers
    return SuggestedReviewers(root=[*picks, *added][:MAX_SUGGESTED_REVIEWERS])


def _new_source_issue_authors(
    team: Team, report_id: str, source_issues: Sequence[SourceIssue] | None
) -> list[SuggestedReviewerEntry]:
    """The authors of the source issues this edit adds, skipping the issues the report already names,
    so a retried edit makes no GitHub calls."""
    if not source_issues:
        return []
    held = source_issues_by_report(team_id=team.id, report_ids=[report_id]).get(report_id, [])
    new_issues = [issue for issue in source_issues if issue not in held]
    return source_issue_author_reviewers(team_id=team.id, issues=new_issues) if new_issues else []


def _reviewer_reasons(reviewers: SuggestedReviewers | None, proposal: ReviewerProposal | None = None) -> list[str]:
    """The scout-authored `reason` strings from resolved reviewer picks, for the safety judge.

    Reasons persist in the suggested-reviewers artefact, which action-capable report agents read as
    part of the work log — so they go in front of the judge like a note or a suggested prompt does.
    A `no_suitable_owner` reason lands in the work log note too, so it goes in front of the judge as well."""
    reasons = [entry.reason for entry in reviewers.root if entry.reason] if reviewers is not None else []
    if proposal is not None and proposal.outcome_reason:
        reasons.append(proposal.outcome_reason)
    return reasons


def _link_reasons(links: Sequence[ReportLink]) -> list[str]:
    """The scout-authored `reason` strings from the links an emit or edit writes, for the safety judge.

    A reason persists in the report-link artefact and renders in the work log that action-capable
    report agents read, so it goes in front of the judge like a reviewer reason does."""
    return [link.reason for link in links if link.reason]


def _assert_emit_link_targets_live(team: Team, links: Sequence[ReportLink]) -> None:
    """Reject an emit whose links name a dead or foreign report, before the judge and repo selection.

    A scout can easily name a well-formed id that no longer resolves, and the write would reject it
    only after both were paid for. Does a DB read, so callers on the async path must bridge it."""
    missing = missing_link_targets(team_id=team.id, links=links)
    if missing:
        raise InvalidScoutReportError(f"Report {missing[0]} was not found in this project.")


def _connected_repositories(team_id: int) -> list[str]:
    """The repos the team's own GitHub installation can reach, or an empty list when it has none.

    Reads the cache as-is and never starts the selection sandbox, which is what keeps the gate-skipped
    path the cheap one."""
    from products.tasks.backend.facade.repo_selection import (
        list_team_connected_repositories,  # noqa: PLC0415 — break worker-boot import cycle
    )

    return list_team_connected_repositories(team_id)


def _extract_linked_repository(
    title: str, summary: str, evidence: list[ReportEvidence], connected_repos: list[str]
) -> str | None:
    """Find the single connected GitHub repository linked in the report content, or None.

    Report content quotes ingested project data, so a link in it is untrusted: matching against the
    team's connected repos is what stops a linked upstream or attacker-placed repo from becoming a
    target. Ambiguity resolves to nothing too — a report linking two connected repos names no single
    one, and guessing between them would seed a wrong target for a later Create PR run."""
    return extract_linked_repo("\n".join([title, summary, *(e.description for e in evidence)]), connected_repos)


def _refresh_inferred_repository(*, team_id: int, report_id: str, attribution: ArtefactAttribution) -> None:
    """Re-derive an inferred `repo_selection` from a report's rewritten title and summary.

    An inferred target is a reading of the report's text, so a rewrite that moves the report onto a
    different repository leaves it pointing somewhere the report no longer describes. Only a selection
    this same inference wrote is re-derived; one the scout named, the selection agent chose, or a
    person picked is a decision, not a reading, and a content edit does not overturn it. A person's
    pick is stored `autostart_eligible=False` like an inferred one, so it is told apart by its author.

    New content that links nothing keeps the existing target. A repository the reader can override at
    Create PR time costs less than clearing it, since a cleared selection reads as the scout's
    deliberate no-repo and suppresses the cascade that would otherwise still find a target.
    """
    from products.signals.backend.report_generation.select_repo import (
        persisted_repo_selection,  # noqa: PLC0415 — keeps the sandbox stack off this module's import path
    )

    selection = persisted_repo_selection(report_id)
    if selection is None or selection.autostart_eligible or selection.repository is None:
        return
    if repo_selection_set_by_person(team_id, report_id):
        return
    report = SignalReport.objects.filter(team_id=team_id, id=report_id).values("title", "summary").first()
    if report is None:
        return
    linked = extract_linked_repo(
        "\n".join([report["title"] or "", report["summary"] or ""]), _connected_repositories(team_id)
    )
    if linked is None or linked == selection.repository:
        return
    set_scout_report_inferred_repository(
        team_id=team_id,
        report_id=report_id,
        repository=linked,
        attribution=attribution,
    )


def _settled_repository(report_id: str) -> str | None:
    """The repository the report points at right now, read from its stored selection."""
    from products.signals.backend.report_generation.select_repo import (
        persisted_repo_selection,  # noqa: PLC0415 — keeps the sandbox stack off this module's import path
    )

    selection = persisted_repo_selection(report_id)
    return selection.repository if selection is not None else None


def _with_scout_research_context(
    team: Team, run: SignalScoutRun | None, selection: RepoSelectionResult | None
) -> RepoSelectionResult | None:
    metadata = (run.metadata or {}) if run is not None else {}
    if run is None or not metadata.get("github_optional"):
        return selection
    task_run = tasks_facade.get_task_run(run.task_run_id, team_id=team.id)
    state = task_run.state if task_run else {}
    if not metadata.get("repositories") and "github_read_access_available" not in state:
        return selection
    code_available = bool(metadata.get("repositories") or state.get("github_read_access_available"))
    if selection is None:
        selection = RepoSelectionResult(
            repository=None, reason="The scout did not select a repository.", autostart_eligible=False
        )
    selection.research_context = ReportResearchContext(
        mode="code" if code_available else "data_only",
        repository_status="available" if code_available else "github_unavailable",
    )
    return selection


def _resolve_report_repository(
    *,
    team_id: int,
    repository: str | None,
    title: str,
    summary: str,
    evidence: list[ReportEvidence],
) -> RepoSelectionResult | None:
    """Resolve the scout's `repository` input into a `repo_selection` artefact (or None to write none).

    ``NO_REPO`` -> explicitly no repo; ``"owner/repo"`` -> that repo (validated, lowercased). The scout
    owns this decision, so an omitted repository never starts a selection agent: the report content is
    scanned for one linked connected repository instead, a cheap deterministic match that gives a person
    clicking Create PR a target. That inferred selection is `autostart_eligible=False`, because the scout
    did not name it. Does a DB read, so callers on the async path must bridge it."""
    repository = _normalize_repository(repository)
    if repository == NO_REPO:
        return RepoSelectionResult(repository=None, reason="No repository selected, so this report has no draft PR.")
    if repository is not None:
        return RepoSelectionResult(repository=repository, reason="Repository named in the report.")
    linked = _extract_linked_repository(title, summary, evidence, _connected_repositories(team_id))
    if linked is None:
        return None
    return RepoSelectionResult(
        repository=linked,
        reason=INFERRED_REPOSITORY_REASON,
        autostart_eligible=False,
    )


async def _maybe_autostart_report(*, team_id: int, report_id: str) -> None:
    """Best-effort autostart hand-off after a report surfaced. Reconstructs the autostart inputs from
    the report's artefacts (the same shared entry point the reviewer-edit hook uses) and swallows
    failures so a draft-PR hiccup never fails the emit. No-ops unless the report is immediately
    actionable, has a repo + priority, and a suggested reviewer clears their autonomy threshold."""
    from products.signals.backend.auto_start import (
        maybe_autostart_from_report_artefacts,  # noqa: PLC0415 — break worker-boot import cycle
    )

    try:
        await maybe_autostart_from_report_artefacts(
            team_id=team_id, report_id=report_id, implementation_spend_kind="scout_triggered_implementation"
        )
    except Exception:
        logger.exception("signals_scout.emit_report: autostart failed", extra={"report_id": report_id})


# Telemetry caps for the report content carried on the lifecycle events. The signal channel surfaces a
# finding's content on `signal_emitted` (via `_telemetry_props_from_extra`); the report channel now does
# the same so internal consumers (dashboards, alerts, CDP forwards) can act on a report's substance, not
# just its ids/status. Summary gets a wider cap than the signal channel's 256 — that limit silently clips
# real content — while still bounding the event payload.
#
# This is a deliberate, scoped exception to the signal channel's `extra`-passthrough policy (see the
# `_telemetry_props_from_extra` comment in `facade/api.py`). That policy keeps the opaque `extra` blob to
# truncated scalars because it can nest *uncurated* customer-derived content (raw SQL, replay history) the
# scout never authored. These fields are the opposite: a curated, scout-authored report title/summary —
# the deliberate product output — not an arbitrary nested blob. They're forwarded by name (no blob
# passthrough) and length-capped here, which is what makes carrying them acceptable.
#
# The summary cap must comfortably exceed what CDP forwards deliver downstream — a Slack forward posts
# the event's `summary` verbatim, so a cap below the authored length silently cuts the message mid-content
# (this happened at 2000). 10000 bounds the payload while leaving digest-style summaries intact; the
# report row itself allows up to MAX_REPORT_SUMMARY_LENGTH.
_MAX_TELEMETRY_SUMMARY_LEN = 10000
_MAX_TELEMETRY_TEXT_LEN = 1000


def _clip(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None


def _forwarded_summary(summary: str | None) -> str | None:
    """A report summary as a consumer of the lifecycle events should read it.

    The `chart:` references in it resolve only in the inbox, and these events carry `chart_count`
    rather than the charts, so a CDP destination posting the summary shows a reader link syntax
    pointing at nothing. Reduced to the labels, as both Slack paths already do. Reports written
    before charts existed hold no such reference, so nothing about them changes."""
    return _clip(strip_chart_references(summary) if summary else summary, _MAX_TELEMETRY_SUMMARY_LEN)


# Values of the `report_kind` classification property on the report-channel lifecycle events.
REPORT_KIND_SELF_IMPROVEMENT = "self_improvement"
REPORT_KIND_FINDING = "finding"
# Values of the `self_improvement_topic` classification property.
SELF_IMPROVEMENT_TOPIC_SPEND = "spend"
SELF_IMPROVEMENT_TOPIC_SKILL = "skill"


def _report_classification_props(
    effective_title: str | None,
    effective_brief: str | None = None,
    self_improvement_topic: str | None = None,
) -> dict[str, Any]:
    """Derived classification dimensions stamped on both report-channel lifecycle events (and their
    customer-facing copies): `report_kind` (enum, breakdown-friendly) + `is_self_improvement_report`
    (bool, filter-friendly) + `has_brief` (whether the report holds a brief after the call) +
    `self_improvement_topic` (`spend` / `skill`, null for a report that is not a self-improvement
    report; see `_self_improvement_topic`). Classified server-side off the title contract the prompt mandates
    (`SELF_IMPROVEMENT_REPORT_TITLE_PREFIX`, matched leniently via `prompt.is_self_improvement_title`) rather
    than scout-declared, so the flag can't be omitted by the model and needs no tool-schema change.
    This helper is the single extension point for future derived telemetry dimensions — add them here
    so the emit and edit events never drift apart."""
    is_self_improvement = is_self_improvement_title(effective_title)
    return {
        "report_kind": REPORT_KIND_SELF_IMPROVEMENT if is_self_improvement else REPORT_KIND_FINDING,
        "is_self_improvement_report": is_self_improvement,
        "has_brief": bool(effective_brief),
        "self_improvement_topic": self_improvement_topic if is_self_improvement else None,
    }


def _self_improvement_topic(*, author: ReportAuthor, title: str | None) -> str | None:
    """The topic of a self-improvement report a call filed or edited, else None.

    `spend` when the run behind the call has already written its own `improve:<skill>:spend`
    scratchpad entry, else `skill`. Derived from the run's writes rather than the title, so the
    spend-awareness prompt needs no title contract. Nothing is stored on the report, so each event
    describes the run that made the call. Best-effort: the report write has committed, so a failed
    read leaves the event without a topic.
    """
    if not is_self_improvement_title(title):
        return None
    run = author.scout_run
    try:
        spend = run is not None and run_wrote_spend_suggestion(run_id=run.id, team_id=run.team_id)
    except Exception:
        logger.warning("signals_scout: failed to read spend suggestion writes", extra=author.log_extra())
        return None
    return SELF_IMPROVEMENT_TOPIC_SPEND if spend else SELF_IMPROVEMENT_TOPIC_SKILL


# Customer-facing copies of the report-channel lifecycle events, captured into the scout's *own team*
# project (via `capture_internal`) — distinct from the `signals_scout_report_*` events above, which go to
# PostHog's internal analytics via the `posthoganalytics` SDK. Landing them in the team's own event stream
# lets a team act on its scout reports with no PostHog-side wiring: HogQL/insights/alerts over the events,
# or a CDP destination (e.g. the Slack destination) filtering on the event and templating off `report_url`
# / `title` / `summary`. The `$` prefix marks a PostHog-generated event (cf. `$session_summary_ready`,
# `$ai_tag`), keeping them out of a customer's own custom-event namespace.
CUSTOMER_REPORT_EMITTED_EVENT = "$scout_report_emitted"
CUSTOMER_REPORT_EDITED_EVENT = "$scout_report_edited"
_REPORT_EVENT_SOURCE = "signals_scout_report"

# Gate-skip reasons that mean the scout isn't active — deliberately off (`scout_emit_disabled` /
# `source_disabled`) or fail-closed because its dispatch-time config is gone (`scout_config_missing`,
# from a deleted/nulled `SignalScoutConfig`). See `_preflight_emit_gates`. An inactive scout must produce
# no side effects, so its attempt is still recorded on the internal stream but is NOT fanned out as a
# customer-facing, automation-driving event. A member's capped create (`user_daily_report_limit`) is
# refused the same way, since nothing was filed, and so is a filing for an issue an open report already
# names (`source_issue_already_reported`), whose `report_id` is that other report. Other gate-skips that
# represent a real, customer-controlled condition (e.g. `ai_processing_not_approved`) still forward the
# raw event.
_INACTIVE_SKIP_REASONS = frozenset(
    {
        "scout_emit_disabled",
        "source_disabled",
        "scout_config_missing",
        USER_REPORT_DAILY_LIMIT_REASON,
        SOURCE_ISSUE_ALREADY_REPORTED_REASON,
    }
)


@dataclass
class _ReportForward:
    """The payload for the customer-facing fan-out, built on the sync/DB thread and handed to
    `_forward_report_event_to_team` — so the blocking `capture_internal` HTTP can be offloaded off the
    DB-thread pool (via `asyncio.to_thread` on the async path) instead of running inside it."""

    event_name: str
    distinct_id: str
    event_uuid: str
    properties: dict[str, Any]


def _report_url(team_id: int, report_id: str | None) -> str | None:
    """Inbox deep link for an authored report, or None when no report exists yet (gate-skipped emit)."""
    if not report_id:
        return None
    return build_report_url(team_id, report_id, ReportLinkSource.SCOUT)


def _chart_event_key(chart: ReportChartInput) -> str:
    """Identity + content of one chart, for the edit event's dedup key. `sort_keys` keeps the query's
    serialization stable so an identical re-append hashes the same across worker processes.

    Encoded as JSON rather than joined on a separator: the fields are scout-authored free text, so any
    separator can appear inside one of them and two different charts would key the same (a title
    ending in the separator versus a caption starting with it)."""
    return json.dumps(
        [chart.chart_id, chart.title, chart.caption or "", chart.size or "", chart.query],
        sort_keys=True,
        separators=(",", ":"),
    )


def _link_event_key(link: ReportLink) -> list[str]:
    """The parts of one written link that make an edit distinct for ingestion.

    The reason rides along with the kind and the target, because two edits that link the same pair
    the same way with different reasons are two real mutations. Keyed on the kind and target alone,
    the second one hashes like the first and ingestion drops its event, the way the charts part
    keys on a chart's content rather than its id.
    """
    return [link.kind.value, link.report_id, link.reason or ""]


def _metric_event_key(metric: ReportMetricInput) -> str:
    comparison = [metric.comparison.value, metric.comparison.label] if metric.comparison is not None else None
    return json.dumps(
        [
            metric.metric_id,
            metric.title,
            metric.kind,
            metric.role,
            metric.value,
            metric.value_at,
            metric.series,
            metric.value_format,
            metric.unit,
            metric.caption,
            comparison,
            metric.query,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )


def _report_event_uuid(*parts: object, structured: bool = False) -> str:
    """Deterministic event uuid from the parts that identify a distinct emit/edit. A retried capture of the
    same authored report (or an identical re-applied edit) collapses to one event at ingestion instead of
    double-firing a destination — `emit_report`/`edit_report` are non-idempotent, so the same logical action
    can reach this path more than once. Distinct actions (a different report, a different edit) differ in
    the parts and stay separate events.

    Two encodings, and the split is deliberate. Every shape that predates charts keeps the key it has
    always hashed to: a rolling deploy runs both versions at once, so re-encoding those would give the
    two workers different uuids for one action and ingestion would let the retry through as a second
    event — the exact double-fire this function exists to prevent.

    An edit carrying charts, suggested prompts, or appended evidence is a new shape with no key to
    preserve, so it takes a JSON-encoded one under its own namespace, for the reason `_chart_event_key`
    gives one level down: the parts are scout-authored free text, so joined on a separator a note of
    `x|<the chart key>` on a chartless edit would key the same as a note of `x` on an edit appending
    that chart, and ingestion would drop the second. The namespace literal still reads `_charted`
    because charts were the first shape to take this branch and its hashes are already in ingestion;
    renaming it would re-key them."""
    if structured:
        key = json.dumps(["" if part is None else str(part) for part in parts], separators=(",", ":"))
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"signals_scout_report_charted:{key}"))
    key = "|".join("" if part is None else str(part) for part in parts)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"signals_scout_report:{key}"))


def _forward_report_event_to_team(*, team: Team, forward: _ReportForward) -> None:
    """Mirror a report-channel lifecycle event into the scout's own team project through the sanctioned
    `capture_internal` path, so the team can drive HogQL / alerts / CDP destinations off its reports.
    Person processing is OFF with a synthetic per-scout `distinct_id` — a report is the scout's output, not
    an end-user action, so it must never create or merge a person profile. `capture_internal` is a blocking
    HTTP call (2s default timeout); the async callers offload it via `asyncio.to_thread` so it never holds a
    DB-thread-pool thread. Best-effort: a forward failure must never fail or mask the emit/edit (it only
    feeds downstream automation)."""
    try:
        capture_internal(
            token=team.api_token,
            event_name=forward.event_name,
            event_source=_REPORT_EVENT_SOURCE,
            distinct_id=forward.distinct_id,
            properties=forward.properties,
            event_uuid=forward.event_uuid,
            process_person_profile=False,
        ).raise_for_status()
    except Exception:
        logger.warning(
            "signals_scout: failed to forward report event %s to team project",
            forward.event_name,
            extra={"team_id": team.id, "distinct_id": forward.distinct_id},
        )


async def _forward_report_event_async(team: Team, forward: _ReportForward | None) -> None:
    """Offload the blocking customer-facing forward to a worker thread on the async path, keeping the
    DB-thread pool free for DB work (mirrors the `$session_summary_ready` `asyncio.to_thread` pattern).
    No-op when the capture decided not to fan out (a disabled / dry-run gate-skip)."""
    if forward is not None:
        await asyncio.to_thread(_forward_report_event_to_team, team=team, forward=forward)


def _capture_report_emitted(
    *,
    team: Team,
    author: ReportAuthor,
    result: EmitReportResult,
    evidence_count: int,
    title: str,
    summary: str,
    actionability: str,
    already_addressed: bool,
    priority: str | None,
    repository: str | None,
    brief: str | None = None,
    chart_count: int = 0,
    metric_count: int = 0,
    suggested_prompt_count: int = 0,
    tag_count: int = 0,
    links: Sequence[ReportLink] = (),
    source_issue_count: int = 0,
) -> _ReportForward | None:
    """Emit the scout-owned `signals_scout_report_emitted` event — the report-channel counterpart to
    `signals_scout_run_finished`, fired once per `emit_report` call that reached a terminal outcome.

    `outcome` is the single dimension to segment the channel funnel on: `gate_skipped` (a preflight gate
    stopped the call before any report existed), `suppressed` (authored but the judge / actionability kept
    it out of the inbox), `surfaced` (landed in the inbox as READY / PENDING_INPUT), or
    `idempotent_replay` (the emit key already had a report, so this call authored nothing — its own
    bucket, so a retry never counts as a second report, and so the retry rate stays measurable), or
    `already_reported` (an open report already names one of the `source_issues`, so this call authored
    nothing; `report_id` is that report, and `skipped_reason` is `source_issue_already_reported`).
    The event also carries the report's content (`title` / `summary` / `actionability` / `priority` / `repository` /
    `safety_explanation`) — parity with the signal channel's `signal_emitted`, so internal consumers
    (dashboards, alerts, CDP forwards) can act on a report's substance, not just its ids. Content rides
    every outcome, including `gate_skipped` (it records what would have been authored). Also stamped
    with the derived classification dimensions (`_report_classification_props`) so e.g. self-improvement
    reports are separable from findings without title heuristics downstream. Keyed on the team
    and carrying the run / task ids so it joins to the run lifecycle events. Best-effort: a capture failure
    must never fail or mask the emit. Accesses `team.organization` — call on a sync thread.

    Returns the customer-facing fan-out payload for the caller to forward, or None to suppress the
    fan-out — a disabled / dry-run gate-skip records the attempt on the internal stream here but must
    not fire an automation-driving event into the team's own project."""
    if result.idempotent_replay:
        outcome = "idempotent_replay"
    elif result.skipped_reason == SOURCE_ISSUE_ALREADY_REPORTED_REASON:
        outcome = "already_reported"
    elif result.skipped_reason is not None:
        outcome = "gate_skipped"
    elif result.emitted:
        outcome = "surfaced"
    else:
        outcome = "suppressed"
    properties = {
        **author.event_properties(),
        **_report_classification_props(title, brief, _self_improvement_topic(author=author, title=title)),
        "report_id": result.report_id,
        "status": result.status,
        "outcome": outcome,
        "skipped_reason": result.skipped_reason,
        "evidence_count": evidence_count,
        "chart_count": chart_count,
        "metric_count": metric_count,
        "suggested_prompt_count": suggested_prompt_count,
        "tag_count": tag_count,
        "link_count": len(links),
        "link_kinds": sorted({link.kind.value for link in links}),
        "source_issue_count": source_issue_count,
        "title": title,
        "brief": brief,
        "summary": _forwarded_summary(summary),
        "actionability": actionability,
        "already_addressed": already_addressed,
        "priority": priority,
        "repository": repository,
        "safety_explanation": _clip(result.safety_explanation, _MAX_TELEMETRY_TEXT_LEN),
        "report_url": _report_url(team.id, result.report_id),
    }
    try:
        posthoganalytics.capture(
            event="signals_scout_report_emitted",
            distinct_id=str(team.uuid),
            properties=properties,
            groups=groups(team.organization, team),
        )
    except Exception:
        logger.warning(
            "signals_scout: failed to capture report-emitted analytics event",
            extra={"team_id": team.id, **author.log_extra()},
        )
    if result.skipped_reason in _INACTIVE_SKIP_REASONS:
        return None
    return _ReportForward(
        event_name=CUSTOMER_REPORT_EMITTED_EVENT,
        distinct_id=author.distinct_id,
        event_uuid=_report_event_uuid("emit", author.idempotency_scope, result.report_id, title),
        properties=properties,
    )


def _capture_report_edited(
    *,
    team: Team,
    author: ReportAuthor,
    result: EditReportResult,
    title: str | None,
    summary: str | None,
    note: str | None,
    brief: str | None = None,
    evidence: Sequence[ScoutReportSignal] | None = None,
    suggested_reviewers: list[ReviewerInput] | None = None,
    repository: str | None = None,
    charts: list[ReportChartInput] | None = None,
    metrics: list[ReportMetricInput] | None = None,
    suggested_prompts: list[str] | None = None,
    links: list[ReportLink] | None = None,
    actionability: ActionabilityAssessment | None = None,
    priority: PriorityAssessment | None = None,
    tags: list[str] | None = None,
    source_issues: list[SourceIssue] | None = None,
    pull_requests: list[str] | None = None,
) -> _ReportForward | None:
    """Emit the scout-owned `signals_scout_report_edited` event when a scout mutates an existing report via
    `edit_report`, so edits are observable separately from fresh authorship. `updated_fields` /
    `note_appended` / `reviewers_set` / `repository_set` distinguish a title/summary rewrite from a note-only
    append from a routing change; `title` / `summary` / `note` / `repository` carry the content the edit
    applied (each None when that field wasn't touched) — parity with the emit event so a consumer sees *what* changed, not just
    that something did. Classification (`_report_classification_props`) reads `result.report_title` — the
    report's effective title after the edit — so a note-only append to a self-improvement report still
    classifies correctly. Best-effort; never fails the edit. Accesses `team.organization` — call on a sync
    thread. Returns the customer-facing fan-out payload for the caller to forward, or None when the call
    left the report as it was: `edit_report` is non-idempotent, so a retry restates content the report
    already holds, and there is no earlier event for ingestion to collapse the second one into. Both
    streams stay quiet rather than telling a CDP destination a report changed when it didn't."""
    if not result.changed:
        return None
    topic = _self_improvement_topic(author=author, title=result.report_title)
    properties = {
        **author.event_properties(),
        **_report_classification_props(result.report_title, result.report_brief, topic),
        "report_id": result.report_id,
        "updated_fields": result.updated_fields,
        "note_appended": result.note_appended,
        "evidence_appended": result.evidence_appended,
        "reviewers_set": result.reviewers_set,
        "repository_set": result.repository_set,
        "charts_set": result.charts_set,
        "metrics_set": result.metrics_set,
        "suggested_prompts_set": result.suggested_prompts_set,
        "tags_set": result.tags_set,
        # The iteration counter and its two outcomes. `is_content_revision` is the predicate the cap
        # counts, so the share of edits that are re-confirmation rather than rewrite is readable
        # straight off this event.
        "is_content_revision": result.is_content_revision,
        "content_revision_count": result.content_revision_count,
        "supersedes_implementation": result.supersedes_implementation,
        "corroboration_collapsed": result.corroboration_collapsed,
        "links_appended": result.links_appended,
        "link_kinds": sorted({link.kind.value for link in links or []}),
        "source_issues_appended": result.source_issues_appended,
        "pull_requests_linked": result.pull_requests_linked,
        "decision_fields_set": list(result.decision_fields_set),
        "actionability": actionability.actionability.value
        if "actionability" in result.decision_fields_set and actionability
        else None,
        "already_addressed": actionability.already_addressed
        if "actionability" in result.decision_fields_set and actionability
        else None,
        "priority": priority.priority.value if "priority" in result.decision_fields_set and priority else None,
        "title": _clip(title, MAX_REPORT_TITLE_LENGTH),
        "brief": brief if "brief" in result.updated_fields else None,
        "summary": _forwarded_summary(summary),
        "note": _clip(note, _MAX_TELEMETRY_TEXT_LEN),
        "repository": repository,
        "report_url": _report_url(team.id, result.report_id),
    }
    try:
        posthoganalytics.capture(
            event="signals_scout_report_edited",
            distinct_id=str(team.uuid),
            properties=properties,
            groups=groups(team.organization, team),
        )
    except Exception:
        logger.warning(
            "signals_scout: failed to capture report-edited analytics event",
            extra={"team_id": team.id, **author.log_extra()},
        )
    # Sort `updated_fields` so a retried edit that changed the same set hashes to one `event_uuid` — the
    # set's iteration order isn't guaranteed stable across worker processes, and an unstable key would
    # double-fire a destination on retry. A reviewer-only edit carries no `updated_fields` and no
    # title/summary/note, so two distinct reviewer corrections to the same report in one run would
    # otherwise hash identically and ingestion would collapse the later routing change; key on the
    # reviewer identity too (only when reviewers were set, so non-reviewer edits keep their existing uuid).
    parts: list[object] = [
        "edit",
        author.idempotency_scope,
        result.report_id,
        sorted(result.updated_fields),
        title,
        summary,
        note,
    ]
    if result.reviewers_set and suggested_reviewers:
        parts.append(",".join(sorted(f"{r.github_login or ''}:{r.user_uuid or ''}" for r in suggested_reviewers)))
    # Evidence is a valid sole input too, so two evidence-only edits to one report in a run share
    # every other part and would hash identically. Key on the observations, and field-tag the part so
    # an empty encoding can't collide with another field's, for the reasons the prompts part below
    # gives. A genuinely identical re-send still hashes the same and stays one event, like the charts.
    #
    # `source_id` rides in the key with the description, because the same prose recorded under two
    # source ids is two distinct rows on the report. Keyed on the description alone, the second
    # append hashes like the first and ingestion drops its event.
    appended_evidence = evidence if result.evidence_appended and evidence else None
    if appended_evidence:
        observations = [[signal.description, signal.source_id] for signal in appended_evidence]
        parts.append(f"evidence:{json.dumps(observations, separators=(',', ':'))}")
    # Charts are a valid *sole* input to an edit, so the same reasoning applies: two chart-only edits to
    # one report in a run carry no updated_fields and no title/summary/note, and would hash identically —
    # ingestion would collapse the second and the team would never see that chart land. Key on the charts
    # too, only when charts were set, so every other edit keeps its existing uuid. An edit that clears
    # the charts is keyed on its empty list for the same reason: it is a distinct instruction from the
    # edit that set them, and hashing it identically would drop the clear.
    #
    # The key is the charts' *content*, not just their ids: re-sending an id under a newer window is how a
    # scout refreshes a chart, so keying on ids alone would collapse exactly the refresh the team wants to
    # hear about. A genuinely identical re-send still hashes the same and stays one event.
    #
    # Kept in the scout's order, unlike the reviewer key above. Reviewers are a set — the order they
    # arrive in says nothing, so sorting is what makes a retry hash the same. Charts render in the
    # order they were sent, so a reorder is a real change to what the report shows, and sorting them
    # here would hash it identically to the edit before it and let ingestion drop it.

    # A repository correction is a valid sole input too, so two corrections to one report in a run
    # share every other part and would hash identically — ingestion would collapse the second and the
    # team would never see the report reach its final target. Field-tagged for the reason the prompts
    # part below gives, and appended only when the edit set one, so every other edit keeps its uuid.
    if result.repository_set:
        parts.append(f"repository:{repository}")
    if charts is not None:
        parts.append(json.dumps([_chart_event_key(c) for c in charts], separators=(",", ":")))
    if metrics is not None:
        parts.append(f"metrics:{json.dumps([_metric_event_key(metric) for metric in metrics], separators=(',', ':'))}")
    # Suggested prompts are a valid sole input too, and carry the same collision: two prompt-only
    # edits to one report in a run share every other part. Appended only when they were set, so an
    # edit that doesn't mention them keeps the key its shape already hashes to — and kept in the
    # scout's order, like the charts above, because the inbox renders the rows in that order.
    #
    # Field-tagged, unlike the charts part: both encode to `[]` when the edit clears them, so an
    # untagged prompt clear would hash identically to a chart clear on the same report and ingestion
    # would drop whichever landed second. The tag goes on the newer field so the charts part keeps
    # the key it already hashes to (see `_report_event_uuid` on why re-encoding it is unsafe).
    if suggested_prompts is not None:
        parts.append(f"suggested_prompts:{json.dumps(suggested_prompts, separators=(',', ':'))}")
    # Links are a valid sole input too, so two link-only edits to one report in a run share every
    # other part and would hash identically. Field-tagged for the reason the prompts part gives, and
    # appended only when the edit wrote links, so every other edit keeps the uuid its shape already
    # hashes to. Kept in the scout's order: the rows land in that order on the report.
    appended_links = links if result.links_appended and links else None
    if appended_links:
        written = [_link_event_key(link) for link in appended_links]
        parts.append(f"links:{json.dumps(written, separators=(',', ':'))}")
    # A decision change is a valid sole input too, so two decision-only edits to one report in a run
    # would otherwise hash identically. Field-tagged and appended only when the edit set one.
    decision_key: dict[str, object] = {}
    if "actionability" in result.decision_fields_set and actionability is not None:
        decision_key["actionability"] = actionability.model_dump(mode="json")
    if "priority" in result.decision_fields_set and priority is not None:
        decision_key["priority"] = priority.model_dump(mode="json")
    if decision_key:
        parts.append(f"decision:{json.dumps(decision_key, sort_keys=True, separators=(',', ':'))}")
    # Tags are a valid sole input too. Field-tagged and appended only when the edit changed them.
    written_tags = tags if result.tags_set is not None and tags is not None else None
    if written_tags is not None:
        parts.append(f"tags:{json.dumps(written_tags, separators=(',', ':'))}")
    # Source issues are a valid sole input too. Field-tagged and appended only when the edit wrote one.
    appended_source_issues = source_issues if result.source_issues_appended and source_issues else None
    if appended_source_issues:
        parts.append(f"source_issues:{json.dumps([issue.url for issue in appended_source_issues])}")
    # Pull requests are a valid sole input too. Field-tagged and appended only when the edit linked one.
    linked_pull_requests = pull_requests if result.pull_requests_linked and pull_requests else None
    if linked_pull_requests:
        parts.append(f"pull_requests:{json.dumps(linked_pull_requests)}")
    # A brief is a valid sole input too, and two brief-only edits to one report share every other part.
    # Field-tagged and appended only when the edit changed it, so a clear keys apart from a set.
    written_brief = brief if "brief" in result.updated_fields and brief is not None else None
    if written_brief is not None:
        parts.append(f"brief:{json.dumps(written_brief)}")
    return _ReportForward(
        event_name=CUSTOMER_REPORT_EDITED_EVENT,
        distinct_id=author.distinct_id,
        event_uuid=_report_event_uuid(
            *parts,
            structured=charts is not None
            or metrics is not None
            or suggested_prompts is not None
            or appended_evidence is not None
            or appended_links is not None
            or result.repository_set
            or bool(decision_key)
            or written_tags is not None
            or appended_source_issues is not None
            or linked_pull_requests is not None
            or written_brief is not None,
        ),
        properties=properties,
    )


@_private_report_gateway_async
@_report_quality_checks_async("emit_report")
async def emit_report(
    *,
    team: Team,
    author: ReportAuthor,
    title: str,
    summary: str,
    evidence: list[ReportEvidence],
    actionability_explanation: str,
    actionability: str,
    already_addressed: bool = False,
    brief: str | None = None,
    repository: str | None = None,
    priority: str | None = None,
    priority_explanation: str | None = None,
    suggested_reviewers: list[ReviewerInput] | None = None,
    charts: list[ReportChartInput] | None = None,
    metrics: list[ReportMetricInput] | None = None,
    suggested_prompts: list[str] | None = None,
    links: list[ReportLinkInput] | None = None,
    idempotency_key: str | None = None,
    tags: list[str] | None = None,
    source_issues: list[str] | None = None,
) -> EmitReportResult:
    """Author a full report: judge for safety, then persist at the judged status. Async entry (used by
    the in-Temporal runner); routes the sync DB work through `database_sync_to_async`.

    `repository` / `priority` / `priority_explanation` / `suggested_reviewers` are the optional
    autostart inputs (custom_agent parity): with them a surfaced, immediately-actionable report can
    open a draft PR. They're only resolved/written when the report actually surfaces.

    `brief` is the optional one-line lead a Slack post of the report shows (see `report_brief.py`).

    `charts` are the optional queries the inbox renders on the report, and `suggested_prompts` the
    optional prompts (questions or next-step actions) it offers above the report's "Ask AI" box.

    `links` are typed links from the new report to others. They are written with the report, so the
    link gates see a `duplicate_of` or `depends_on` link before autostart decides.

    `source_issues` are the GitHub issue URLs the report is about. They are written with the report,
    so the issue's own signal groups into it, and a READY report comments a link on each issue when
    the team opted into the GitHub writeback. When an open report already names one of the issues, no
    report is created: the result carries `source_issue_already_reported` and that report's id, so the
    scout edits it instead. A `follow_up_of`, `part_of`, `depends_on` or `recurrence_of` link to that
    report files a separate report anyway.

    `tags` are the report's slug tags. A private trial does not keep them.

    `idempotency_key` names this emission, so a retry after a timeout returns the first report instead
    of a twin (see `_emit_idempotency_key`). One is derived from the content when the caller supplies
    none, so a resent call is safe either way."""
    author.assert_owned_by(team)
    run = author.scout_run
    trial_store = _trial_store(run) if run is not None else None
    if trial_store is not None and links:
        await database_sync_to_async(_reject_trial_report_links, thread_sensitive=False)(trial_store, links)
    if trial_store is not None and source_issues:
        await database_sync_to_async(_reject_trial_source_issues, thread_sensitive=False)(trial_store, source_issues)
    _validate_emit_inputs(title, summary, evidence)
    chart_contents = _build_charts(charts)
    # Off the loop because the gate reads a feature flag, which can block on the flag service.
    allowed_metrics = await database_sync_to_async(_allowed_metrics, thread_sensitive=False)(team, metrics)
    metric_contents = _build_metrics(allowed_metrics)
    prompt_contents = _build_suggested_prompts(suggested_prompts)
    built_links = _build_links(links)
    built_source_issues = _build_source_issues(source_issues)
    built_tags = _build_tags(tags) or []
    # Validate the explicit repository format up front (cheap, pure) so a malformed `owner/repo` fails
    # before the safety-judge LLM call rather than after.
    _normalize_repository(repository)
    signals = _build_signals(evidence)
    validate_scout_report(title, summary, signals)
    actionability_assessment = _build_actionability(
        explanation=actionability_explanation, choice=actionability, already_addressed=already_addressed
    )
    priority_assessment = _build_priority(priority, priority_explanation)
    emit_key = _emit_idempotency_key(
        author=author, supplied=idempotency_key, title=title, summary=summary, evidence=evidence
    )

    async def finish(result: EmitReportResult) -> EmitReportResult:
        if trial_store is not None:
            return result
        # Every exit reports the same call, so the capture and the fan-out sit here, not beside each return.
        forward = await database_sync_to_async(_capture_report_emitted, thread_sensitive=False)(
            team=team,
            author=author,
            result=result,
            evidence_count=len(evidence),
            title=title,
            summary=summary,
            actionability=actionability,
            already_addressed=already_addressed,
            priority=priority,
            repository=repository,
            brief=brief,
            chart_count=len(chart_contents),
            metric_count=len(metric_contents),
            suggested_prompt_count=len(prompt_contents),
            tag_count=len(built_tags),
            links=built_links,
            source_issue_count=len(built_source_issues),
        )
        await _forward_report_event_async(team, forward)
        return result

    # Ahead of the gates: the report this emission already authored outranks a gate the project has
    # crossed since, and answering a retry with "skipped" would hide a report that exists.
    if trial_store is not None:
        trial_existing = await database_sync_to_async(trial_store.report_for_key, thread_sensitive=False)(emit_key)
        if trial_existing is not None:
            return _trial_replay(trial_existing)
        existing = None
    else:
        existing = await database_sync_to_async(find_scout_report_by_idempotency_key, thread_sensitive=False)(
            team_id=team.id, idempotency_key=emit_key
        )
    if existing is not None:
        return await finish(_replay_result(existing))

    # Resolves user_uuid → github_login (a DB read), so bridge it off the event loop. Runs before the
    # safety judge so an unresolvable reviewer fails fast rather than after paying for the LLM call.
    reviewers = await database_sync_to_async(_build_suggested_reviewers, thread_sensitive=False)(
        team, suggested_reviewers, skill_name=author.skill_name
    )

    preflight = (
        await database_sync_to_async(_preflight_report_emission, thread_sensitive=False)(team, trial_store.run)
        if trial_store is not None
        else await database_sync_to_async(author.preflight_skip_reason, thread_sensitive=False)(team)
    )
    if preflight is not None:
        return await finish(_gate_skip_result(preflight))

    await database_sync_to_async(_assert_emit_link_targets_live, thread_sensitive=False)(team, built_links)

    refusal = await database_sync_to_async(_source_issue_refusal, thread_sensitive=False)(
        team.id, built_source_issues, built_links
    )
    if refusal is not None:
        return await finish(refusal)

    async with funded_report(
        team=team, run_id=run.task_run_id if run else None, emission_key=emit_key
    ) as funded_report_id:
        attribution = await database_sync_to_async(author.attribution, thread_sensitive=False)()
        judgement = await judge_scout_report(
            team_id=team.id,
            title=title,
            summary=summary,
            signals=signals,
            actionability=actionability_assessment,
            brief=brief,
            charts=chart_contents,
            metrics=metric_contents,
            suggested_prompts=prompt_contents,
            reviewer_reasons=_reviewer_reasons(reviewers),
            link_reasons=_link_reasons(built_links),
            tags=built_tags,
        )
        surfaced = _surfaced(judgement.status)
        repo_selection = (
            await database_sync_to_async(_resolve_report_repository, thread_sensitive=False)(
                team_id=team.id,
                repository=repository,
                title=title,
                summary=summary,
                evidence=evidence,
            )
            if surfaced
            else None
        )
        if surfaced:
            repo_selection = await database_sync_to_async(_with_scout_research_context, thread_sensitive=False)(
                team, run, repo_selection
            )
        if surfaced and built_source_issues:
            authors = await database_sync_to_async(source_issue_author_reviewers, thread_sensitive=False)(
                team_id=team.id, issues=built_source_issues
            )
            reviewers = _with_source_issue_authors(reviewers, authors)
        if surfaced and reviewers is not None:
            # Re-stamp owner provenance from the live owner set after the judge wait (see
            # `_stamp_owner_provenance`) — autostart trusts the stored stamp.
            reviewers = await database_sync_to_async(_stamp_owner_provenance, thread_sensitive=False)(
                team, reviewers, skill_name=author.skill_name
            )
        if trial_store is not None:
            return await database_sync_to_async(_capture_trial_report, thread_sensitive=False)(
                store=trial_store,
                title=title,
                summary=summary,
                signals=signals,
                judgement=judgement,
                repo_selection=repo_selection,
                repository_input=repository,
                priority=priority_assessment,
                reviewers=reviewers,
                charts=chart_contents,
                metrics=metric_contents,
                suggested_prompts=prompt_contents,
                emit_key=emit_key,
                brief=brief,
            )
        try:
            persisted = await database_sync_to_async(create_scout_report, thread_sensitive=False)(
                team_id=team.id,
                title=title,
                summary=summary,
                signals=signals,
                attribution=attribution,
                brief=brief,
                status=judgement.status,
                safety=judgement.safety,
                actionability=judgement.actionability,
                repo_selection=repo_selection,
                priority=priority_assessment if surfaced else None,
                suggested_reviewers=reviewers if surfaced else None,
                charts=chart_contents,
                metrics=metric_contents,
                # A judged-unsafe report keeps its prose for audit, but not its prompts: a suppressed report
                # is still reachable from the Dismissed view, where a click would hand the judge-rejected
                # wording to an action-capable agent run.
                suggested_prompts=prompt_contents if judgement.safety.choice else (),
                # Same reason as the prompts: an unsafe report must not steer another report's autostart.
                links=built_links if judgement.safety.choice else (),
                # Same reason: an unsafe report must not capture the issue's signals or comment on it.
                source_issues=built_source_issues if judgement.safety.choice else (),
                # Same reason as the prompts: other report scouts read the team's tags in their prompts.
                tags=built_tags if judgement.safety.choice else (),
                # Don't index the backing observations of a safety-suppressed (unsafe) report — they'd
                # otherwise become semantic-search / matching context despite never surfacing.
                emit_signals=judgement.safety.choice,
                run=author.scout_run,
                idempotency_key=emit_key,
                funded_report_id=funded_report_id,
                created_by_id=author.user_id,
                proposed_reviewer_count=len(suggested_reviewers or []),
                reviewer_outcome=_emit_reviewer_outcome(suggested_reviewers),
            )
        except ScoutReportAlreadyEmittedError as already_emitted:
            # The retry arrived while this call was still judging, so both reached the insert. The winner's
            # report is the answer, and the Slack delivery and autostart below are its business, not ours.
            return await finish(_replay_result(already_emitted.existing))
        except SourceIssueAlreadyReportedError as already_reported:
            # Another filing for the same issue committed while this call was judging.
            return await finish(
                _source_issue_already_reported_result(already_reported.issue, already_reported.existing)
            )
        if surfaced:
            if author.scout_run is not None:
                await database_sync_to_async(queue_configured_scout_slack_delivery, thread_sensitive=False)(
                    run_id=author.scout_run.id,
                    output_type="report",
                    output_id=persisted.report_id,
                    # A report is emitted once, so its id is the natural idempotency key (mirrors
                    # findings using the emission id); edits keep per-delivery ids since each notifies.
                    delivery_id=persisted.report_id,
                )
            await _maybe_autostart_report(team_id=team.id, report_id=persisted.report_id)
        return await finish(_emit_result(persisted.report_id, judgement))


@_private_report_gateway
@_report_quality_checks("emit_report")
def emit_report_sync(
    *,
    team: Team,
    author: ReportAuthor,
    title: str,
    summary: str,
    evidence: list[ReportEvidence],
    actionability_explanation: str,
    actionability: str,
    already_addressed: bool = False,
    brief: str | None = None,
    repository: str | None = None,
    priority: str | None = None,
    priority_explanation: str | None = None,
    suggested_reviewers: list[ReviewerInput] | None = None,
    charts: list[ReportChartInput] | None = None,
    metrics: list[ReportMetricInput] | None = None,
    suggested_prompts: list[str] | None = None,
    links: list[ReportLinkInput] | None = None,
    idempotency_key: str | None = None,
    tags: list[str] | None = None,
    source_issues: list[str] | None = None,
) -> EmitReportResult:
    """Sync entry used by the DRF view path. Mirrors `emit_report` but keeps the sync DB work on the
    calling thread/connection (gates, persist) — only the safety-judge LLM call and the autostart
    hand-off are bridged via `async_to_sync` (each runs before/after the
    report transaction, so they don't share its connection). Wrapping the whole async function instead
    would run every DB op on a separate connection, which a request's transaction can't see."""
    author.assert_owned_by(team)
    run = author.scout_run
    trial_store = _trial_store(run) if run is not None else None
    _reject_trial_report_links(trial_store, links)
    _reject_trial_source_issues(trial_store, source_issues)
    _validate_emit_inputs(title, summary, evidence)
    chart_contents = _build_charts(charts)
    metric_contents = _build_metrics(_allowed_metrics(team, metrics))
    prompt_contents = _build_suggested_prompts(suggested_prompts)
    built_links = _build_links(links)
    built_source_issues = _build_source_issues(source_issues)
    built_tags = _build_tags(tags) or []
    # Validate the explicit repository format up front (cheap, pure) so a malformed `owner/repo` fails
    # before the safety-judge LLM call rather than after.
    _normalize_repository(repository)
    signals = _build_signals(evidence)
    validate_scout_report(title, summary, signals)
    actionability_assessment = _build_actionability(
        explanation=actionability_explanation, choice=actionability, already_addressed=already_addressed
    )
    priority_assessment = _build_priority(priority, priority_explanation)
    emit_key = _emit_idempotency_key(
        author=author, supplied=idempotency_key, title=title, summary=summary, evidence=evidence
    )

    def finish(result: EmitReportResult) -> EmitReportResult:
        if trial_store is not None:
            return result
        # The sync twin of `emit_report.finish` — see there for why the capture lives in one place.
        forward = _capture_report_emitted(
            team=team,
            author=author,
            result=result,
            evidence_count=len(evidence),
            title=title,
            summary=summary,
            actionability=actionability,
            already_addressed=already_addressed,
            priority=priority,
            repository=repository,
            brief=brief,
            chart_count=len(chart_contents),
            metric_count=len(metric_contents),
            suggested_prompt_count=len(prompt_contents),
            tag_count=len(built_tags),
            links=built_links,
            source_issue_count=len(built_source_issues),
        )
        if forward is not None:
            _forward_report_event_to_team(team=team, forward=forward)
        return result

    if trial_store is not None:
        trial_existing = trial_store.report_for_key(emit_key)
        if trial_existing is not None:
            return _trial_replay(trial_existing)
        existing = None
    else:
        existing = find_scout_report_by_idempotency_key(team_id=team.id, idempotency_key=emit_key)
    if existing is not None:
        return finish(_replay_result(existing))

    reviewers = _build_suggested_reviewers(team, suggested_reviewers, skill_name=author.skill_name)

    preflight = (
        _preflight_report_emission(team, trial_store.run)
        if trial_store is not None
        else author.preflight_skip_reason(team)
    )
    if preflight is not None:
        return finish(_gate_skip_result(preflight))

    _assert_emit_link_targets_live(team, built_links)

    refusal = _source_issue_refusal(team.id, built_source_issues, built_links)
    if refusal is not None:
        return finish(refusal)

    with funded_report_sync(
        team=team, run_id=run.task_run_id if run else None, emission_key=emit_key
    ) as funded_report_id:
        attribution = author.attribution()
        judgement = async_to_sync(judge_scout_report)(
            team_id=team.id,
            title=title,
            summary=summary,
            signals=signals,
            actionability=actionability_assessment,
            brief=brief,
            charts=chart_contents,
            metrics=metric_contents,
            suggested_prompts=prompt_contents,
            reviewer_reasons=_reviewer_reasons(reviewers),
            link_reasons=_link_reasons(built_links),
            tags=built_tags,
        )
        surfaced = _surfaced(judgement.status)
        repo_selection = (
            _resolve_report_repository(
                team_id=team.id,
                repository=repository,
                title=title,
                summary=summary,
                evidence=evidence,
            )
            if surfaced
            else None
        )
        if surfaced:
            repo_selection = _with_scout_research_context(team, run, repo_selection)
        if surfaced and built_source_issues:
            reviewers = _with_source_issue_authors(
                reviewers, source_issue_author_reviewers(team_id=team.id, issues=built_source_issues)
            )
        if surfaced and reviewers is not None:
            # Re-stamp owner provenance from the live owner set after the judge wait (see
            # `_stamp_owner_provenance`) — autostart trusts the stored stamp.
            reviewers = _stamp_owner_provenance(team, reviewers, skill_name=author.skill_name)
        if trial_store is not None:
            return _capture_trial_report(
                store=trial_store,
                title=title,
                summary=summary,
                signals=signals,
                judgement=judgement,
                repo_selection=repo_selection,
                repository_input=repository,
                priority=priority_assessment,
                reviewers=reviewers,
                charts=chart_contents,
                metrics=metric_contents,
                suggested_prompts=prompt_contents,
                emit_key=emit_key,
                brief=brief,
            )
        try:
            persisted = create_scout_report(
                team_id=team.id,
                title=title,
                summary=summary,
                signals=signals,
                attribution=attribution,
                brief=brief,
                status=judgement.status,
                safety=judgement.safety,
                actionability=judgement.actionability,
                repo_selection=repo_selection,
                priority=priority_assessment if surfaced else None,
                suggested_reviewers=reviewers if surfaced else None,
                charts=chart_contents,
                metrics=metric_contents,
                # A judged-unsafe report keeps its prose for audit, but not its prompts: a suppressed report
                # is still reachable from the Dismissed view, where a click would hand the judge-rejected
                # wording to an action-capable agent run.
                suggested_prompts=prompt_contents if judgement.safety.choice else (),
                # Same reason as the prompts: an unsafe report must not steer another report's autostart.
                links=built_links if judgement.safety.choice else (),
                # Same reason: an unsafe report must not capture the issue's signals or comment on it.
                source_issues=built_source_issues if judgement.safety.choice else (),
                # Same reason as the prompts: other report scouts read the team's tags in their prompts.
                tags=built_tags if judgement.safety.choice else (),
                # Don't index the backing observations of a safety-suppressed (unsafe) report — they'd
                # otherwise become semantic-search / matching context despite never surfacing.
                emit_signals=judgement.safety.choice,
                run=author.scout_run,
                idempotency_key=emit_key,
                funded_report_id=funded_report_id,
                created_by_id=author.user_id,
                proposed_reviewer_count=len(suggested_reviewers or []),
                reviewer_outcome=_emit_reviewer_outcome(suggested_reviewers),
            )
        except ScoutReportAlreadyEmittedError as already_emitted:
            # As in `emit_report`: a concurrent retry won the insert, so hand back its report.
            return finish(_replay_result(already_emitted.existing))
        except SourceIssueAlreadyReportedError as already_reported:
            return finish(_source_issue_already_reported_result(already_reported.issue, already_reported.existing))
        if surfaced:
            if author.scout_run is not None:
                queue_configured_scout_slack_delivery(
                    run_id=author.scout_run.id,
                    output_type="report",
                    output_id=persisted.report_id,
                    delivery_id=persisted.report_id,
                )
            async_to_sync(_maybe_autostart_report)(team_id=team.id, report_id=persisted.report_id)
        return finish(_emit_result(persisted.report_id, judgement))


def _do_edit_report(
    *,
    team: Team,
    author: ReportAuthor,
    report_id: str,
    title: str | None,
    summary: str | None,
    append_note: str | None,
    append_evidence: list[ScoutReportSignal] | None,
    reviewers: SuggestedReviewers | None,
    repository: str | None,
    charts: list[ReportChart] | None,
    metrics: list[ReportMetric] | None,
    suggested_prompts: list[str] | None,
    reviewer_proposal: ReviewerProposal | None = None,
    links: list[ReportLink] | None = None,
    supersedes_implementation: bool = False,
    corroboration_only: bool = False,
    actionability: ActionabilityAssessment | None = None,
    priority: PriorityAssessment | None = None,
    tags: list[str] | None = None,
    source_issues: list[SourceIssue] | None = None,
    pull_requests: list[str] | None = None,
    brief: str | None = None,
) -> EditReportResult:
    """Fully-sync edit core (no LLM step). The async/sync entrypoints both funnel here — directly in
    the sync path, via `database_sync_to_async` in the async path. The autostart re-eval bridges an
    async hand-off via `async_to_sync`, safe on this sync thread.

    `brief` follows the edit contract the issue fields do not: None keeps the stored brief, an empty
    string clears it, and any other value replaces it. A changed brief lands in `updated_fields`, so it
    queues the same Slack delivery a title change does, but it is not a content revision: it restates
    the summary rather than changing what the report says.

    `repository` arrives already normalized (`_normalize_repository`): None leaves the report's
    selection alone, the `NO_REPO` sentinel clears it, and an `owner/repo` repoints the report.

    `reviewers` arrives already resolved (`_build_suggested_reviewers` in the entrypoints, before the
    safety judge): resolution is the only step that can reject caller input, so a combined edit with a
    bad reviewer fails before the judge spends an LLM call and before any write. None leaves existing
    reviewers untouched; a supplied set replaces them, with owner provenance stamped so a picked owner
    can't become the autostart identity. The only entries added to the scout's picks are the authors
    of source issues this edit adds (`_with_source_issue_authors`)."""
    _assert_edit_gates(team, author, report_id)
    if corroboration_only and not append_note:
        raise InvalidScoutReportError("corroboration_only requires append_note")
    run = author.scout_run
    trial_store = _author_trial_store(author)
    if trial_store is not None:
        return _capture_trial_edit(
            store=trial_store,
            report_id=report_id,
            title=title,
            summary=summary,
            append_note=append_note,
            append_evidence=append_evidence,
            reviewers=reviewers,
            repository=repository,
            charts=charts,
            metrics=metrics,
            suggested_prompts=suggested_prompts,
            supersedes_implementation=supersedes_implementation,
            corroboration_only=corroboration_only,
            actionability=actionability,
            priority=priority,
            brief=brief,
        )

    attribution = author.attribution()
    # Read before the transaction opens, because each pull request the report does not link yet costs a
    # GitHub API call, and a lock held across that call would block every other write to the report.
    pull_request_details = (
        resolve_scout_report_pull_requests(
            team_id=team.id,
            report_id=report_id,
            pull_request_urls=pull_requests,
            report_repository=_decided_repository_after_edit(report_id, repository),
        )
        if pull_requests
        else []
    )
    # Read before the transaction for the same reason: each issue the report does not name yet costs a
    # GitHub call to find who filed it.
    source_issue_authors = _new_source_issue_authors(team, report_id, source_issues)
    content_fields: list[str] = []
    brief_changed = False
    note_appended = False
    repository_set = False
    links_appended = 0
    source_issues_appended = 0
    source_issue_authors_added = False
    pull_requests_linked = 0
    evidence_document_ids: list[str] = []
    charts_changed = False
    metrics_changed = False
    prompts_changed = False
    tags_changed = False
    content_revision_count = 0
    corroboration_collapsed = False
    supersede_recorded = False
    decision_fields_set: list[str] = []
    reviewer_warnings: tuple[EditReportWarning, ...] = ()
    implementation_context = (
        prepare_scout_supersession(team_id=team.id, report_id=report_id, title=title, summary=summary)
        if supersedes_implementation
        else NO_IMPLEMENTATION_CONTEXT
    )
    assignment = ReviewerRules(team=team, report_id=report_id)
    if reviewers is None and reviewer_proposal is not None and reviewer_proposal.outcome != "selected":
        reviewers = SuggestedReviewers(root=[])
    # One edit is one transaction, so a rejection part-way through takes the whole edit with it
    # instead of leaving the report half-changed. The side effects below (autostart, telemetry,
    # delivery) stay outside, and the `on_commit` hooks these writes register fire on this commit.
    with transaction.atomic():
        # Cancellation also locks the TaskRun row before terminalizing it. Lock that same row through
        # the report writes so cancellation and authorship have a defined order: if cancellation wins,
        # this edit sees the terminal status and fails; if this edit wins, cancellation waits for it.
        if run is not None:
            locked_run = (
                SignalScoutRun.objects.for_team(team.id)
                .select_related("task_run")
                .select_for_update(of=("task_run",))
                .filter(pk=run.pk)
                .first()
            )
            if locked_run is None or locked_run.task_run.status != tasks_facade.TaskRunStatus.IN_PROGRESS:
                raise InvalidScoutReportError("edit_report blocked because the task run is not in progress")
        if title is not None or summary is not None:
            # `reviewed` only when the judge saw the whole document this save re-embeds — the
            # entrypoints judged exactly the title/summary supplied. A partial edit merges with a
            # stored field the judge never read (which can itself be an unreviewed PATCH), so it
            # stays fail-closed and keeps the embedding retracted.
            content_fields = update_scout_report(
                team_id=team.id,
                report_id=report_id,
                title=title,
                summary=summary,
                attribution=attribution,
                reviewed=title is not None and summary is not None,
            )
            if content_fields:
                content_revision_count = record_content_revision(team_id=team.id, report_id=report_id)
                # A supersede claim rides on the rewrite, never on its own. Appending a note or
                # re-routing a report says nothing about whether the fix changed, and restating the
                # text the report already carries says nothing at all.
                supersede_recorded = supersedes_implementation and content_revision_count <= MAX_SCOUT_CONTENT_REVISIONS
                record_implementation_decision(
                    team_id=team.id,
                    report_id=report_id,
                    supersede=supersede_recorded,
                    supersede_requested=supersedes_implementation,
                    updated_fields=content_fields,
                    attribution=attribution,
                    author=author.skill_name,
                    implementation_context=implementation_context,
                )
        if brief is not None:
            brief_changed = set_scout_report_brief(
                team_id=team.id,
                report_id=report_id,
                brief=brief,
                attribution=attribution,
                author=author.skill_name,
            )
        if (
            source_issue_authors
            and reviewers is not None
            and (reviewer_proposal is None or reviewer_proposal.outcome == "selected")
        ):
            reviewers = _with_source_issue_authors(reviewers, source_issue_authors)
        # Re-stamp owner provenance from the live owner set at the write: the safety-judge call sits
        # between resolution and this transaction, autostart trusts the stored stamp, and an owner
        # added during that wait must not remain an identity candidate.
        if reviewers is not None:
            reviewers = _stamp_owner_provenance(team, reviewers, skill_name=author.skill_name)
        try:
            reviewers_set = (
                set_scout_report_reviewers(
                    team_id=team.id,
                    report_id=report_id,
                    suggested_reviewers=reviewers,
                    proposal=reviewer_proposal,
                    service=assignment,
                    attribution=attribution,
                    author=author.skill_name,
                )
                if reviewers is not None
                else False
            )
        except (StaleReviewerProposal, ReviewerClearNeedsReason) as error:
            reviewers_set = False
            reviewer_warnings = (EditReportWarning(field="suggested_reviewers", message=str(error)),)
        # The other routing fix: a report that surfaced against the wrong codebase is repointed in
        # place, so the scout corrects it instead of filing a duplicate report to carry the right
        # repository. Omitting the field leaves the report's selection as it stands.
        if repository is not None:
            repository_set = set_scout_report_repository(
                team_id=team.id,
                report_id=report_id,
                repository=None if repository == NO_REPO else repository,
                attribution=attribution,
                author=author.skill_name,
            )
        # The work decision auto-start reads. In the same transaction as the content, so a rewrite
        # and the judgment it supports land together or not at all.
        if actionability is not None or priority is not None:
            decision_fields_set = set_scout_report_decision(
                team_id=team.id,
                report_id=report_id,
                actionability=actionability,
                priority=priority,
                attribution=attribution,
                author=author.skill_name,
            )
        if append_note is not None:
            appended = append_report_note(
                team_id=team.id,
                report_id=report_id,
                note=append_note,
                attribution=attribution,
                author=author.skill_name,
                corroboration_only=corroboration_only,
            )
            note_appended = True
            corroboration_collapsed = appended.collapsed
        # Additive, unlike the charts and prompts below: appended observations join the report's
        # existing evidence rail rather than replacing it, which is why the field is named for it.
        if append_evidence:
            evidence_document_ids = append_report_evidence(
                team_id=team.id,
                report_id=report_id,
                signals=append_evidence,
                attribution=attribution,
                author=author.skill_name,
            )
        # Additive like the evidence above. A link is a fact about two reports, so a later edit
        # adds another rather than replacing the set, and `unlink` is how one comes back off.
        if links:
            links_appended = append_report_links(
                team_id=team.id,
                report_id=report_id,
                links=links,
                attribution=attribution,
            )
        # Additive like the links above. Only an issue the report does not name yet is written, and
        # only that one gets a writeback comment.
        if source_issues:
            source_issues_appended = append_report_source_issues(
                team_id=team.id,
                report_id=report_id,
                source_issues=source_issues,
                attribution=attribution,
            )
            # An edit that sets no reviewers keeps the report's list and adds the new issues' authors to it.
            if source_issues_appended and source_issue_authors and reviewers is None:
                source_issue_authors_added = add_scout_report_reviewers(
                    team_id=team.id,
                    report_id=report_id,
                    additions=_stamp_owner_provenance(
                        team, SuggestedReviewers(root=source_issue_authors), skill_name=author.skill_name
                    ).root,
                    max_reviewers=MAX_SUGGESTED_REVIEWERS,
                    attribution=attribution,
                    author=author.skill_name,
                    service=assignment,
                )
        # Additive like the source issues above. A linked pull request makes the report resolve when it
        # merges, so a scout that found the fix records it here instead of only naming it in the summary.
        if pull_request_details:
            pull_requests_linked = link_scout_report_pull_requests(
                team_id=team.id,
                report_id=report_id,
                pull_requests=pull_request_details,
                attribution=attribution,
            )
        # Replace the report's charts, the way a summary rewrite replaces the summary. Omitting the
        # field leaves the existing ones alone, so an edit that only appends a note keeps them; an
        # explicit empty list takes them down.
        if charts is not None:
            charts_changed = set_report_charts(
                team_id=team.id,
                report_id=report_id,
                charts=charts,
                attribution=attribution,
                author=author.skill_name,
            )
        if metrics is not None:
            metrics_changed = set_report_metrics(
                team_id=team.id,
                report_id=report_id,
                metrics=metrics,
                attribution=attribution,
                author=author.skill_name,
            )
        # Same replace-don't-append contract as the charts above: omitting the field keeps the
        # report's prompts, an explicit empty list takes them down.
        if suggested_prompts is not None:
            prompts_changed = set_report_suggested_prompts(
                team_id=team.id,
                report_id=report_id,
                suggested_prompts=suggested_prompts,
                attribution=attribution,
                author=author.skill_name,
            )
        # Same replace-don't-append contract: omitting the field keeps the report's tags.
        if tags is not None:
            tags_changed = set_scout_report_tags(team_id=team.id, report_id=report_id, tags=tags)
        # `content_revision_count` is the report's running total, the number the scout reasons about
        # the cap with. A revision above already set it to the report's new total; every other edit
        # shape — a note, a reviewer change, cleared charts, or a restatement that diffed to nothing —
        # leaves that total untouched, so read it back rather than echoing the 0 initializer as if the
        # report had never been revised.
        #
        # Inside the transaction, unlike the read-backs below, because those degrade to a best-effort
        # answer and this one cannot: reporting the report as never revised is the wrong answer this
        # read exists to prevent. So a failure here has to take the edit with it. `edit_report` is not
        # retry-safe, and an edit that committed and then reported failure is retried into a second
        # note, a second corroboration count, or a second set of evidence rows.
        if not content_fields:
            content_revision_count = get_content_revision_count(team_id=team.id, report_id=report_id)
    updated_fields = [*content_fields, "brief"] if brief_changed else content_fields
    charts_set = len(charts) if charts is not None and charts_changed else None
    metrics_set = len(metrics) if metrics is not None and metrics_changed else None
    prompts_set = len(suggested_prompts) if suggested_prompts is not None and prompts_changed else None
    tags_set = len(tags) if tags is not None and tags_changed else None
    evidence_appended = len(evidence_document_ids)
    changed = (
        bool(
            updated_fields
            or note_appended
            or reviewers_set
            or repository_set
            or evidence_appended
            or links_appended
            or source_issues_appended
            or pull_requests_linked
            or decision_fields_set
        )
        or charts_set is not None
        or metrics_set is not None
        or prompts_set is not None
        or tags_set is not None
    )
    # Enqueue the edited report's Slack delivery as the first post-commit step — before the slower
    # side effects below (repository inference, autostart) and the tally writes further down. An
    # earlier delivery of the same report may still be building its message, and it reads the report's
    # latest-delivery marker to decide whether to yield to this edit. Claiming that marker here, right
    # after the content commits, keeps the window in which the edit is visible but the marker is not as
    # short as one status read. If the slow work ran first, that earlier delivery could read the freshly
    # committed edit, still find no marker, and post the edited report — the same content this edit's
    # own delivery then posts a second time.
    if changed and run is not None:
        # Mirror emit's surfaced gate: an edit to a suppressed / never-surfaced report must not push
        # its content to a configured destination. The delivery worker re-checks status at send time
        # (the report can be suppressed after enqueue), so this mainly keeps the two paths symmetric
        # and skips queueing work that would no-op.
        #
        # The edit has already committed, so a transient failure on this read must not fail the call or
        # skip the side effects below (repository inference, autostart, the tally) — same best-effort
        # posture as the title read further down. Degrade to None, which the `is not None` guard treats
        # as "don't enqueue"; the delivery is best-effort and `queue_configured_scout_slack_delivery`
        # swallows its own failures anyway.
        try:
            report_status = get_scout_report_status(team_id=team.id, report_id=report_id)
        except Exception:
            logger.warning(
                "signals_scout.edit_report: failed to read report status for slack delivery",
                extra={"team_id": team.id, "report_id": report_id},
            )
            report_status = None
        # Metrics, suggested questions, tags and the repository live in the inbox, nowhere in the Slack
        # message, so an edit that touched only them has nothing to say in the channel — delivering
        # it would post the report a second time byte for byte.
        inbox_only = (
            metrics_set is not None
            or prompts_set is not None
            or tags_set is not None
            or repository_set
            or links_appended
            or source_issues_appended
            or pull_requests_linked
            or decision_fields_set
        ) and not (updated_fields or note_appended or reviewers_set or evidence_appended or charts_set is not None)
        if report_status is not None and _surfaced(report_status) and not inbox_only:
            # An edit that only added a note or evidence leaves the title, summary and charts the
            # Slack report message shows unchanged, so re-posting it would duplicate the message
            # already in the channel. Deliver the addition itself instead; any edit that rewrote the
            # content re-posts the report as before.
            note_only = (note_appended or evidence_appended) and not updated_fields and not charts_changed
            queue_configured_scout_slack_delivery(
                run_id=run.id,
                output_type="report",
                output_id=report_id,
                edit_note=_edit_update_text(append_note, append_evidence) if note_only else None,
            )
    # After the commit, never inside it: a rolled-back edit must not leave signal rows bound to the
    # report. After the delivery claim above too, so the evidence emits don't widen the window in
    # which a prior in-flight delivery can post this edit a second time. A broker failure surfaces to
    # the caller (the counters moved, so the caller has to know the rows did not land).
    if evidence_document_ids:
        emit_appended_report_evidence(
            team_id=team.id,
            report_id=report_id,
            signals=append_evidence or [],
            document_ids=evidence_document_ids,
            skill_name=author.skill_name,
        )
    # A rewrite can move the report onto a different repository, and an inferred target is only ever a
    # reading of that text. Outside the transaction above for the same reason autostart is: it reads
    # the team's GitHub repo cache, which has no business holding the content write open.
    #
    # Ordered before autostart, because one edit can both rewrite the content and add a qualifying
    # reviewer. Autostart reads the selection as it stands and is idempotent, so running it first
    # would open the task against the repository the rewrite just replaced, with no second chance.
    #
    # Best-effort like autostart below: the Slack delivery was already enqueued above, so a raise here
    # must not fail the already-committed edit. A failure returned to the agent triggers a retry, and a
    # retry carrying reviewers or a note enqueues a second full delivery — the duplicate this reorder
    # exists to prevent. Swallow and log; a stale inferred repo is corrected by the next edit.
    if content_fields:
        try:
            _refresh_inferred_repository(team_id=team.id, report_id=report_id, attribution=attribution)
        except Exception:
            logger.exception(
                "signals_scout.edit_report: inferred repository refresh failed",
                extra={"team_id": team.id, "report_id": report_id},
            )
    # What the report holds once every write above has settled. The caller asked for a correction and
    # gets told whether the report took it, instead of a `repository_set` that only reports this
    # process's intent — a target that never reached the artefact leaves the report routed at the
    # wrong codebase, and the next implementation run works there.
    #
    # Best-effort read: the edit has already committed, so a transient failure degrades to "no target
    # known" rather than failing the call and inviting a retry that appends a second note.
    settled_repository: str | None = None
    try:
        settled_repository = _settled_repository(report_id)
    except Exception:
        logger.warning(
            "signals_scout.edit_report: failed to read back the report's repository",
            extra={"team_id": team.id, "report_id": report_id},
        )
    else:
        if repository is not None and settled_repository != (None if repository == NO_REPO else repository):
            # Raised before the autostart hand-off below: a report whose target is not the one this
            # edit named must not open a draft pull request on the strength of this call.
            logger.error(
                "signals_scout.edit_report: repository correction did not persist",
                extra={
                    "team_id": team.id,
                    "report_id": report_id,
                    "requested": repository,
                    "settled": settled_repository,
                },
            )
            raise InvalidScoutReportError(
                f"the repository correction did not persist: the report points at "
                f"{settled_repository or 'no repository'}, not {repository}"
            )
    # Record the edit on the run tally only when something actually changed — a no-op edit (e.g. a
    # title rewrite to its current value, or re-sending the charts already stored) must not claim the
    # run touched the report, or notify its destination a second time about nothing. Ordered BEFORE
    # the autostart hand-off below: autostart's live owner exclusion resolves the touching scouts
    # from this tally, so a first edit recorded after the hand-off would leave the editing scout's
    # own owners out of the exclusion. Both writes swallow their own failures, so they can't block
    # autostart. The Slack delivery for this edit was already enqueued above, so a prior in-flight
    # delivery sees the supersede marker rather than posting the edit a second time.
    if changed and run is not None:
        record_report_edit(team_id=team.id, run_id=run.id, report_id=report_id)
        # Also link the run itself on the report's work log (deduped), so the editing scout's
        # transcript is reachable from the report — not just the run-side `edited_report_ids` tally.
        record_scout_run_task_artefact(team_id=team.id, report_id=report_id, run=run, task_id=attribution.task_id)
    # Keyed on whether *this* edit rewrote the content, unlike the running total the transaction
    # above resolved.
    is_content_revision = bool(content_fields)
    # Routing changes, a new work decision, and a new replacement decision each need an autostart
    # evaluation. Run it after the commit because it spawns a task.
    if reviewers_set or source_issue_authors_added or repository_set or decision_fields_set or supersede_recorded:
        async_to_sync(_maybe_autostart_report)(team_id=team.id, report_id=report_id)
    logger.info(
        "signals_scout.edit_report: edited",
        extra={
            "team_id": team.id,
            "report_id": report_id,
            "fields": updated_fields,
            "note": note_appended,
            "evidence_appended": evidence_appended,
            "reviewers_set": reviewers_set,
            "repository_set": repository_set,
            "charts_set": charts_set,
            "metrics_set": metrics_set,
            "suggested_prompts_set": prompts_set,
            "tags_set": tags_set,
            "content_revision_count": content_revision_count,
            "supersedes_implementation": supersede_recorded,
            "decision_fields_set": decision_fields_set,
            "corroboration_collapsed": corroboration_collapsed,
            "source_issues_appended": source_issues_appended,
            "pull_requests_linked": pull_requests_linked,
        },
    )
    # Resolve the report's effective title for the edited event's classification — the rewritten title
    # when this edit set one, else the stored title (one indexed read; the edits above already proved
    # the report exists for this team). Telemetry-only and best-effort: the edit has already committed,
    # so a transient read failure here must not fail the call (or skip the tally below) — degrade to an
    # unclassified event instead.
    report_title: str | None = title
    if report_title is None:
        try:
            report_title = get_scout_report_title(team_id=team.id, report_id=report_id)
        except Exception:
            logger.warning(
                "signals_scout.edit_report: failed to resolve report title for telemetry",
                extra={"team_id": team.id, "report_id": report_id},
            )
    # Read like the title above: the value this edit wrote when it sent one, else the stored brief.
    report_brief: str | None = (brief or None) if brief is not None else None
    if brief is None:
        try:
            report_brief = get_scout_report_brief(team_id=team.id, report_id=report_id)
        except Exception:
            logger.warning(
                "signals_scout.edit_report: failed to resolve report brief",
                extra={"team_id": team.id, "report_id": report_id},
            )
    result = EditReportResult(
        report_id=report_id,
        updated_fields=updated_fields,
        note_appended=note_appended,
        evidence_appended=evidence_appended,
        reviewers_set=reviewers_set,
        repository_set=repository_set,
        charts_set=charts_set,
        metrics_set=metrics_set,
        suggested_prompts_set=prompts_set,
        tags_set=tags_set,
        repository=settled_repository,
        report_title=report_title,
        report_brief=report_brief,
        is_content_revision=is_content_revision,
        content_revision_count=content_revision_count,
        supersedes_implementation=supersede_recorded,
        corroboration_collapsed=corroboration_collapsed,
        links_appended=links_appended,
        source_issues_appended=source_issues_appended,
        pull_requests_linked=pull_requests_linked,
        decision_fields_set=tuple(decision_fields_set),
        warnings=reviewer_warnings
        + (
            (_supersede_warning(updated_fields=content_fields, content_revision_count=content_revision_count),)
            if supersedes_implementation and not supersede_recorded
            else ()
        ),
    )
    return result


@frozen
class _StoredReportContent:
    title: str = ""
    summary: str = ""
    suggested_prompts: tuple[str, ...] = ()


def _stored_report_content(
    team_id: int,
    report_id: str,
    *,
    title: str | None,
    summary: str | None,
    suggested_prompts: list[str] | None,
) -> _StoredReportContent:
    """The stored fields the edit judge needs because the edit leaves them alone.

    A clicked prompt runs against the report text, so new prompts are judged with the stored text
    and new text with the stored prompts. Reads nothing when the edit needs neither.
    """
    edits_text = title is not None or summary is not None
    new_prompts_need_text = bool(suggested_prompts) and (title is None or summary is None)
    new_text_arms_stored_prompts = edits_text and suggested_prompts is None
    if not (new_prompts_need_text or new_text_arms_stored_prompts):
        return _StoredReportContent()
    report = (
        SignalReport.objects.filter(team_id=team_id, id=report_id)
        .values("title", "summary", "suggested_prompts")
        .first()
    )
    if report is None:
        return _StoredReportContent()
    return _StoredReportContent(
        title=report["title"] or "",
        summary=report["summary"] or "",
        suggested_prompts=tuple(report["suggested_prompts"] or ()) if new_text_arms_stored_prompts else (),
    )


def _assert_edit_gates(team: Team, author: ReportAuthor, report_id: str, appended_evidence: int = 0) -> None:
    """The emit preflight gates, applied to an edit. Shared by the entrypoints (which must gate
    before spending the safety-judge LLM call) and `_do_edit_report` (so a future caller that skips
    the entrypoints still fails closed).

    The refusal carries the same remediation `emit_report` returns alongside its `skipped_reason`.
    An edit blocked by a gate is the identical situation, because the scout has done the work and
    the write will not land, so a bare reason code here would leave it with no next step on one
    channel and a fixable one on the other."""
    run = author.scout_run
    trial_store = _author_trial_store(author)
    preflight = (
        _preflight_report_emission(team, trial_store.run)
        if trial_store is not None
        else author.preflight_skip_reason(team)
    )
    if preflight is not None:
        remediation = remediation_for_skip(preflight)
        detail = f"edit_report blocked by preflight gate: {preflight}"
        raise InvalidScoutReportError(f"{detail}. {remediation}" if remediation else detail)
    if run is not None:
        task_is_in_progress = (
            SignalScoutRun.objects.for_team(team.id)
            .filter(
                pk=run.pk,
                task_run_id=run.task_run_id,
                task_run__status=tasks_facade.TaskRunStatus.IN_PROGRESS,
            )
            .exists()
        )
        if not task_is_in_progress:
            raise InvalidScoutReportError("edit_report blocked because the task run is not in progress")
    if trial_store is not None:
        report = _trial_report_for_edit(trial_store, report_id)
        count = report.document.get("signal_count", 0)
        stored_count = count if isinstance(count, int) else 0
        if report.source_report_id:
            stored_count = (get_scout_report_signal_count(team_id=team.id, report_id=report_id) or 0) + len(
                report.evidence
            )
        if stored_count + appended_evidence > MAX_REPORT_SIGNALS:
            raise InvalidScoutReportError(f"appending evidence exceeds the {MAX_REPORT_SIGNALS} cap")
        return
    # A malformed or foreign report_id must fail here, before the judge LLM call — a hallucinating
    # or retrying scout would otherwise pay full judge latency per bad id only to 400 at the write.
    # Cost gate only, owned by the scout_report service like every other report read.
    if not scout_report_exists(team_id=team.id, report_id=report_id):
        raise InvalidScoutReportError(f"report {report_id} not found for team {team.id}")
    # The report's own cap, applied before the judge for the reason the emit cap is: an append that
    # the write would reject must not pay for an LLM call first. `append_report_evidence` re-checks it
    # under the report lock, which is what actually holds against a concurrent append.
    if appended_evidence:
        stored = get_scout_report_signal_count(team_id=team.id, report_id=report_id) or 0
        if stored + appended_evidence > MAX_REPORT_SIGNALS:
            raise InvalidScoutReportError(
                f"report {report_id} holds {stored} signals; appending {appended_evidence} "
                f"exceeds the {MAX_REPORT_SIGNALS} cap"
            )


def _raise_if_unsafe_edit(safety: SafetyJudgment) -> None:
    """Reject an edit whose new content the safety judge marked unsafe.

    Rejecting the edit, rather than applying it and suppressing the report the way an unsafe emit is
    born SUPPRESSED, keeps the already-surfaced report on the content that passed its own judgment —
    suppress-on-edit would let one bad edit take down a report someone else authored.
    """
    if not safety.choice:
        raise InvalidScoutReportError(f"edit rejected by the safety judge: {safety.explanation}")


def _validate_edit_inputs(
    team: Team,
    author: ReportAuthor,
    title,
    summary,
    append_note,
    append_evidence,
    suggested_reviewers,
    repository,
    charts,
    metrics,
    suggested_prompts,
    links=None,
    actionability=None,
    actionability_explanation=None,
    already_addressed=None,
    priority=None,
    priority_explanation=None,
    tags=None,
    source_issues=None,
    pull_requests=None,
    brief=None,
) -> None:
    author.assert_owned_by(team)
    trial_store = _author_trial_store(author)
    _reject_trial_report_links(trial_store, links)
    _reject_trial_source_issues(trial_store, source_issues)
    _reject_trial_pull_requests(trial_store, pull_requests)
    if trial_store is not None:
        validate_scout_report_text("title", title)
        validate_scout_report_text("summary", summary)
        validate_scout_report_text("note", append_note)
    if summary is not None and len(summary) > MAX_REPORT_SUMMARY_LENGTH:
        raise InvalidScoutReportError(f"summary exceeds {MAX_REPORT_SUMMARY_LENGTH} chars ({len(summary)})")
    if append_note is not None and len(append_note) > MAX_NOTE_CONTENT_LENGTH:
        raise InvalidScoutReportError(f"note exceeds {MAX_NOTE_CONTENT_LENGTH} chars ({len(append_note)})")
    if append_evidence:
        if len(append_evidence) > MAX_REPORT_SIGNALS:
            raise InvalidScoutReportError(
                f"edit_report accepts at most {MAX_REPORT_SIGNALS} evidence items ({len(append_evidence)})"
            )
        for item in append_evidence:
            if not item.description.strip():
                raise InvalidScoutReportError("evidence description must not be empty")
            if len(item.description) > MAX_EVIDENCE_DESCRIPTION_LENGTH:
                raise InvalidScoutReportError(
                    f"evidence description exceeds {MAX_EVIDENCE_DESCRIPTION_LENGTH} chars ({len(item.description)})"
                )
    # `charts` / `suggested_prompts` are checked against None rather than falsiness: an explicit
    # empty list clears them, so a clear-only edit is a real edit and must not be rejected as empty.
    if (
        title is None
        and summary is None
        and append_note is None
        and not append_evidence
        and suggested_reviewers is None
        and repository is None
        and charts is None
        and metrics is None
        and suggested_prompts is None
        and not links
        and actionability is None
        and actionability_explanation is None
        and already_addressed is None
        and priority is None
        and priority_explanation is None
        and tags is None
        and not source_issues
        and not pull_requests
        and brief is None
    ):
        raise InvalidScoutReportError(
            "edit_report needs at least one of title, summary, brief, append_note, append_evidence, "
            "suggested_reviewers, repository, charts, metrics, suggested_prompts, links, actionability, priority, "
            "tags, source_issues, pull_requests"
        )


@_private_report_gateway_async
@_report_quality_checks_async("edit_report")
async def edit_report(
    *,
    team: Team,
    author: ReportAuthor,
    report_id: str,
    title: str | None = None,
    summary: str | None = None,
    brief: str | None = None,
    append_note: str | None = None,
    append_evidence: list[ReportEvidence] | None = None,
    suggested_reviewers: list[ReviewerInput] | None = None,
    repository: str | None = None,
    charts: list[ReportChartInput] | None = None,
    metrics: list[ReportMetricInput] | None = None,
    suggested_prompts: list[str] | None = None,
    reviewer_proposal: ReviewerProposal | None = None,
    links: list[ReportLinkInput] | None = None,
    supersedes_implementation: bool = False,
    corroboration_only: bool = False,
    actionability: str | None = None,
    actionability_explanation: str | None = None,
    already_addressed: bool | None = None,
    priority: str | None = None,
    priority_explanation: str | None = None,
    tags: list[str] | None = None,
    source_issues: list[str] | None = None,
    pull_requests: list[str] | None = None,
) -> EditReportResult:
    """Edit an existing inbox report: rewrite title/summary/brief, append a note or fresh evidence, set
    suggested reviewers, and/or repoint it at another repository (both re-run autostart, so a report
    that was missing a qualifying reviewer or a repository can open a draft PR).
    Team-scoped fail-closed in the service. Async entry; runs the sync edit core in the thread pool.

    Content-changing edits pass the same safety judge as `emit_report` before anything is written
    (see `_raise_if_unsafe_edit`); an unsafe edit is rejected whole and the report keeps what it
    had."""
    if reviewer_proposal is not None and reviewer_proposal.outcome != "selected" and suggested_reviewers is None:
        suggested_reviewers = []
    await database_sync_to_async(_validate_edit_inputs, thread_sensitive=False)(
        team,
        author,
        title,
        summary,
        append_note,
        append_evidence,
        suggested_reviewers,
        repository,
        charts,
        metrics,
        suggested_prompts,
        links,
        actionability,
        actionability_explanation,
        already_addressed,
        priority,
        priority_explanation,
        tags,
        source_issues,
        pull_requests,
        brief,
    )
    # Validated up front (cheap, pure) so a malformed `owner/repo` fails before the safety-judge call.
    normalized_repository = _normalize_repository(repository)
    built_actionability = _build_edit_actionability(
        choice=actionability, explanation=actionability_explanation, already_addressed=already_addressed
    )
    built_priority = _build_edit_priority(priority, priority_explanation)
    built_evidence = _build_signals(append_evidence) if append_evidence else None
    built_charts = _build_edit_charts(charts)
    built_prompts = _build_edit_suggested_prompts(suggested_prompts)
    built_links = _build_links(links)
    built_source_issues = _build_source_issues(source_issues)
    built_pull_requests = _build_pull_requests(pull_requests)
    built_tags = _build_tags(tags)
    # Off the loop because the gate reads a feature flag, which can block on the flag service.
    allowed_metrics = await database_sync_to_async(_allowed_metrics, thread_sensitive=False)(team, metrics)
    built_metrics = _build_edit_metrics(allowed_metrics)
    # Gates before the judge, mirroring emit: a disabled or dry-run scout must not spend an LLM call.
    await database_sync_to_async(_assert_edit_gates, thread_sensitive=False)(
        team, author, report_id, len(built_evidence or [])
    )
    # Reviewers resolve before the judge too: resolution is the one step that rejects caller input
    # (an unresolvable user_uuid 400s), so a bad reviewer must not cost a judge call first.
    built_reviewers = await database_sync_to_async(_build_suggested_reviewers, thread_sensitive=False)(
        team, suggested_reviewers, skill_name=author.skill_name
    )
    stored = await database_sync_to_async(_stored_report_content, thread_sensitive=False)(
        team.id, report_id, title=title, summary=summary, suggested_prompts=built_prompts
    )
    _raise_if_unsafe_edit(
        await judge_edited_report_content(
            team_id=team.id,
            title=title,
            summary=summary,
            brief=brief,
            stored_title=stored.title,
            stored_summary=stored.summary,
            stored_suggested_prompts=stored.suggested_prompts,
            note=append_note,
            signals=built_evidence or (),
            charts=built_charts or (),
            metrics=built_metrics or (),
            suggested_prompts=built_prompts or (),
            reviewer_reasons=_reviewer_reasons(built_reviewers, reviewer_proposal),
            link_reasons=_link_reasons(built_links),
            decision_explanations=_decision_explanations(built_actionability, built_priority),
            tags=built_tags or (),
        )
    )
    result = await database_sync_to_async(_do_edit_report, thread_sensitive=False)(
        team=team,
        author=author,
        report_id=report_id,
        title=title,
        summary=summary,
        brief=brief,
        append_note=append_note,
        append_evidence=built_evidence,
        reviewers=built_reviewers
        if suggested_reviewers is None or built_reviewers is not None
        else SuggestedReviewers(root=[]),
        reviewer_proposal=reviewer_proposal,
        repository=normalized_repository,
        charts=built_charts,
        metrics=built_metrics,
        suggested_prompts=built_prompts,
        links=built_links,
        supersedes_implementation=supersedes_implementation,
        corroboration_only=corroboration_only,
        actionability=built_actionability,
        priority=built_priority,
        tags=built_tags,
        source_issues=built_source_issues,
        pull_requests=built_pull_requests,
    )
    if _author_trial_store(author) is not None:
        return result
    forward = await database_sync_to_async(_capture_report_edited, thread_sensitive=False)(
        team=team,
        author=author,
        result=result,
        title=title,
        summary=summary,
        note=append_note,
        brief=brief,
        evidence=built_evidence,
        suggested_reviewers=suggested_reviewers,
        repository=normalized_repository,
        charts=charts,
        # The gated set, so the event reports what the edit wrote rather than what the scout asked for.
        metrics=allowed_metrics,
        suggested_prompts=suggested_prompts,
        links=built_links,
        actionability=built_actionability,
        priority=built_priority,
        tags=built_tags,
        source_issues=built_source_issues,
        pull_requests=built_pull_requests,
    )
    await _forward_report_event_async(team, forward)
    return result


@_private_report_gateway
@_report_quality_checks("edit_report")
def edit_report_sync(
    *,
    team: Team,
    author: ReportAuthor,
    report_id: str,
    title: str | None = None,
    summary: str | None = None,
    brief: str | None = None,
    append_note: str | None = None,
    append_evidence: list[ReportEvidence] | None = None,
    suggested_reviewers: list[ReviewerInput] | None = None,
    repository: str | None = None,
    charts: list[ReportChartInput] | None = None,
    metrics: list[ReportMetricInput] | None = None,
    suggested_prompts: list[str] | None = None,
    reviewer_proposal: ReviewerProposal | None = None,
    links: list[ReportLinkInput] | None = None,
    supersedes_implementation: bool = False,
    corroboration_only: bool = False,
    actionability: str | None = None,
    actionability_explanation: str | None = None,
    already_addressed: bool | None = None,
    priority: str | None = None,
    priority_explanation: str | None = None,
    tags: list[str] | None = None,
    source_issues: list[str] | None = None,
    pull_requests: list[str] | None = None,
) -> EditReportResult:
    """Sync entry used by the DRF view path. Same behavior as `edit_report`, on the calling thread."""
    if reviewer_proposal is not None and reviewer_proposal.outcome != "selected" and suggested_reviewers is None:
        suggested_reviewers = []
    _validate_edit_inputs(
        team,
        author,
        title,
        summary,
        append_note,
        append_evidence,
        suggested_reviewers,
        repository,
        charts,
        metrics,
        suggested_prompts,
        links,
        actionability,
        actionability_explanation,
        already_addressed,
        priority,
        priority_explanation,
        tags,
        source_issues,
        pull_requests,
        brief,
    )
    # Validated up front (cheap, pure) so a malformed `owner/repo` fails before the safety-judge call.
    normalized_repository = _normalize_repository(repository)
    built_actionability = _build_edit_actionability(
        choice=actionability, explanation=actionability_explanation, already_addressed=already_addressed
    )
    built_priority = _build_edit_priority(priority, priority_explanation)
    built_evidence = _build_signals(append_evidence) if append_evidence else None
    built_charts = _build_edit_charts(charts)
    built_prompts = _build_edit_suggested_prompts(suggested_prompts)
    built_links = _build_links(links)
    built_source_issues = _build_source_issues(source_issues)
    built_pull_requests = _build_pull_requests(pull_requests)
    built_tags = _build_tags(tags)
    allowed_metrics = _allowed_metrics(team, metrics)
    built_metrics = _build_edit_metrics(allowed_metrics)
    # Gates before the judge, mirroring emit: a disabled or dry-run scout must not spend an LLM call.
    _assert_edit_gates(team, author, report_id, len(built_evidence or []))
    # Reviewers resolve before the judge too: resolution is the one step that rejects caller input
    # (an unresolvable user_uuid 400s), so a bad reviewer must not cost a judge call first.
    built_reviewers = _build_suggested_reviewers(team, suggested_reviewers, skill_name=author.skill_name)
    stored = _stored_report_content(team.id, report_id, title=title, summary=summary, suggested_prompts=built_prompts)
    _raise_if_unsafe_edit(
        async_to_sync(judge_edited_report_content)(
            team_id=team.id,
            title=title,
            summary=summary,
            brief=brief,
            stored_title=stored.title,
            stored_summary=stored.summary,
            stored_suggested_prompts=stored.suggested_prompts,
            note=append_note,
            signals=built_evidence or (),
            charts=built_charts or (),
            metrics=built_metrics or (),
            suggested_prompts=built_prompts or (),
            reviewer_reasons=_reviewer_reasons(built_reviewers, reviewer_proposal),
            link_reasons=_link_reasons(built_links),
            decision_explanations=_decision_explanations(built_actionability, built_priority),
            tags=built_tags or (),
        )
    )
    result = _do_edit_report(
        team=team,
        author=author,
        report_id=report_id,
        title=title,
        summary=summary,
        brief=brief,
        append_note=append_note,
        append_evidence=built_evidence,
        reviewers=built_reviewers
        if suggested_reviewers is None or built_reviewers is not None
        else SuggestedReviewers(root=[]),
        reviewer_proposal=reviewer_proposal,
        repository=normalized_repository,
        charts=built_charts,
        metrics=built_metrics,
        suggested_prompts=built_prompts,
        links=built_links,
        supersedes_implementation=supersedes_implementation,
        corroboration_only=corroboration_only,
        actionability=built_actionability,
        priority=built_priority,
        tags=built_tags,
        source_issues=built_source_issues,
        pull_requests=built_pull_requests,
    )
    if _author_trial_store(author) is not None:
        return result
    forward = _capture_report_edited(
        team=team,
        author=author,
        result=result,
        title=title,
        summary=summary,
        note=append_note,
        brief=brief,
        evidence=built_evidence,
        suggested_reviewers=suggested_reviewers,
        repository=normalized_repository,
        charts=charts,
        # The gated set, so the event reports what the edit wrote rather than what the scout asked for.
        metrics=allowed_metrics,
        suggested_prompts=suggested_prompts,
        links=built_links,
        actionability=built_actionability,
        priority=built_priority,
        tags=built_tags,
        source_issues=built_source_issues,
        pull_requests=built_pull_requests,
    )
    if forward is not None:
        _forward_report_event_to_team(team=team, forward=forward)
    return result
