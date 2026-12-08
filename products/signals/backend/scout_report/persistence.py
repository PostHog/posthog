"""Direct report-authoring write paths for the scout `emit_report` / `edit_report` channel.

This is the second emit channel for Signals scouts. The first one (`scout_harness/tools/emit.py`)
forwards a weak signal through `emit_signal()` and lets the grouping pipeline decide whether it
becomes a report. Here an opted-in scout has already done the research and authors the `SignalReport`
itself — so we write the report directly (like `custom_agent/persistence.py`), bypassing the
embedding-NN matcher and the promotion state machine.

The report is NOT signal-less, though. Writing it WITHOUT backing signals would break every read-side
consumer that derives state from a report's signals (source filter/chips, the `/signals/` tab, the
inbox-validation scout, snooze accounting). So we reuse the grouping pipeline's *storage substrate* —
not its matcher: each constituent observation the agent supplies is written to `document_embeddings`
as a normal `signals/signal` row with `report_id` pre-set in `metadata`, exactly the shape
`assign_and_emit_signal_activity` writes (minus the match step). The embedding worker generates the
vectors from the Kafka message, same as the pipeline. This makes an agentic report indistinguishable
from a pipeline report to read-side machinery.

Consistency caveat (documented, accepted): the signal rows go Kafka -> MV -> ClickHouse and are NOT
atomic with the Postgres report write. A read immediately after `create_scout_report` may see
`signal_count=N` in Postgres but zero rows in ClickHouse for ~1s. Callers (and the emit-and-inspect
test loop) must tolerate this lag.
"""

from __future__ import annotations

import json
import uuid
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Literal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from asgiref.sync import async_to_sync
from pydantic import JsonValue, TypeAdapter, ValidationError
from rest_framework.renderers import JSONRenderer

from posthog.schema import EmbeddingModelName

from posthog.api.embedding_worker import emit_embedding_request
from posthog.dataclasses import frozen
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.team.team import Team

from products.signals.backend.artefact_schemas import (
    SIGNALS_PRODUCT,
    TASK_RUN_TYPE_SCOUT,
    ActionabilityAssessment,
    ArtefactContentValidationError,
    ImplementationDecision,
    ImplementationDispatch,
    NoteArtefact,
    PriorityAssessment,
    ReportLink,
    ReviewerState,
    SafetyJudgment,
    SourceIssue,
    SuggestedReviewerEntry,
    SuggestedReviewers,
    SummaryChange,
    TaskRunArtefact,
    TitleChange,
)
from products.signals.backend.constants import FIRST_REPORT_SCOUT, first_report_idempotency_key
from products.signals.backend.enums import ReportLinkWritePath, SignalSourceProduct
from products.signals.backend.implementation_authorization import ImplementationAuthorization
from products.signals.backend.models import (
    MAX_SCOUT_CONTENT_REVISIONS,
    MAX_SCOUT_REPORT_NOTES,
    ArtefactAttribution,
    SignalActorKind,
    SignalReport,
    SignalReportArtefact,
    SignalReportPullRequest,
    SignalScoutRun,
)
from products.signals.backend.pull_requests import apply_report_completion, link_pull_request
from products.signals.backend.repo_corrections import SCOUT_REPOSITORY_REASON
from products.signals.backend.report_assignments import InvalidPullRequestUrl, PullRequestDetails, _pull_request_details
from products.signals.backend.report_brief import MAX_REPORT_BRIEF_LENGTH, normalize_report_brief
from products.signals.backend.report_charts import ReportChart, chart_batch_error
from products.signals.backend.report_generation.resolve_reviewers import ReviewerPayloadIndex, bounded_reviewer_reason
from products.signals.backend.report_generation.reviewer_telemetry import capture_suggested_reviewers_resolved
from products.signals.backend.report_generation.select_repo import RepoSelectionResult, persisted_repo_selection
from products.signals.backend.report_metrics import ReportMetric, metric_batch_error
from products.signals.backend.report_prompts import normalize_suggested_prompts, suggested_prompts_batch_error
from products.signals.backend.report_tags import is_reference_tag, set_report_tags
from products.signals.backend.reviewer_rules import ReviewerProposal, ReviewerRules, contains_reviewer
from products.signals.backend.scout_harness.tags import slugify_tag
from products.signals.backend.scout_harness.tools.emit import SCOUT_SIGNAL_WEIGHT, SOURCE_PRODUCT, SOURCE_TYPE
from products.signals.backend.source_issues import append_source_issues, lock_source_issues, reported_source_issue
from products.signals.backend.spend import SignalMetadataChange, submit_signal_metadata_updates
from products.signals.backend.supersession import NO_IMPLEMENTATION_CONTEXT, research_implementation_context
from products.signals.backend.trial.funding import direct_report_funding_snapshot

if TYPE_CHECKING:
    from products.signals.backend.supersession import ImplementationResearchContext

logger = logging.getLogger(__name__)

# The `reason` on a selection read out of the report's own text. Shared with the emit path so the two
# writers of an inferred selection stay indistinguishable to anything reading the artefact.
INFERRED_REPOSITORY_REASON = "Linked GitHub repository found in the report content."

# Matches the grouping pipeline's signal rows (`assign_and_emit_signal_activity`): a scout-authored
# report's backing rows live in the same `document_embeddings` space so read-side queries that filter
# by `(product, document_type)` see them identically.
_EMBEDDING_PRODUCT = "signals"
_EMBEDDING_DOCUMENT_TYPE = "signal"
_EMBEDDING_RENDERING = "plain"

# Defensive cap: a single authored report shouldn't carry an unbounded evidence list. The agent groups
# its own observations; this is a harness circuit breaker, mirroring `MAX_EVIDENCE_ENTRIES` on emit.
MAX_REPORT_SIGNALS = 50

# How many of the team's most recently created reports `scout_report_tags_in_use` reads, tagged or
# not, and how many slugs it returns. Recent reports carry the vocabulary the fleet uses now.
_TAGS_IN_USE_REPORT_SAMPLE = 500
MAX_TAGS_IN_USE = 30


class InvalidScoutReportError(ValueError):
    """The caller tried to author/edit a report with an invalid shape (empty title, no signals, ...)."""


@dataclass(frozen=True)
class ExistingScoutReport:
    """A report an `idempotency_key` already resolves to, and the status it currently holds."""

    report_id: str
    status: SignalReport.Status


class ReviewerClearNeedsReason(Exception):
    """A `no_suitable_owner` edit tried to clear a non-empty reviewer list without a reason.

    The edit keeps the current reviewers: an earlier pick (often the owner the skill names) must not
    be lost to an unexplained empty result."""


class ScoutReportAlreadyEmittedError(Exception):
    """`create_scout_report` was called with an `idempotency_key` a report already holds.

    Not an error the caller has to fix: it is how the emit path learns that this emission already
    landed, so it can return the first report instead of authoring a twin. Carries the report the key
    resolves to."""

    def __init__(self, existing: ExistingScoutReport) -> None:
        super().__init__(f"report {existing.report_id} already holds this idempotency key")
        self.existing = existing


class SourceIssueAlreadyReportedError(Exception):
    """`create_scout_report` was called with a source issue that an open report already names.

    The emit path turns this into a refusal that hands the scout the open report, so the scout adds
    its findings to that report instead of opening a second one for the same issue."""

    def __init__(self, issue: SourceIssue, existing: ExistingScoutReport) -> None:
        super().__init__(f"report {existing.report_id} already names {issue.url}")
        self.issue = issue
        self.existing = existing


@dataclass(frozen=True)
class ScoutReportSignal:
    """One observation backing an authored report — written as a `signals/signal` embedding row.

    `description` is the text that gets embedded and rendered to the research/safety surfaces.
    `source_id` is a stable identifier for the observation within the report (so a later
    `edit_report` can address it for soft-delete). `document_id` is the ClickHouse row id; left
    unset it is generated, but an edit that soft-deletes a prior signal must pass the original
    `document_id` so the ReplacingMergeTree supersedes the live row rather than adding a sibling.
    """

    description: str
    source_id: str
    weight: float
    timestamp: datetime | None = None
    extra: dict = field(default_factory=dict)
    document_id: str | None = None


@dataclass(frozen=True)
class PersistedScoutReport:
    report_id: str
    signal_count: int
    total_weight: float
    # The ClickHouse `document_id`s written for the backing signals, in input order. Lets a caller
    # (and the run tally) tie the report back to its signal rows without a scan, and gives a later
    # `edit_report` the ids it needs to soft-delete a specific observation.
    signal_document_ids: list[str]


def create_scout_report(
    *,
    team_id: int,
    title: str,
    summary: str,
    signals: Sequence[ScoutReportSignal],
    attribution: ArtefactAttribution,
    brief: str | None = None,
    status: SignalReport.Status = SignalReport.Status.READY,
    safety: SafetyJudgment | None = None,
    actionability: ActionabilityAssessment | None = None,
    repo_selection: RepoSelectionResult | None = None,
    priority: PriorityAssessment | None = None,
    suggested_reviewers: SuggestedReviewers | None = None,
    charts: Sequence[ReportChart] = (),
    metrics: Sequence[ReportMetric] = (),
    suggested_prompts: Sequence[str] = (),
    links: Sequence[ReportLink] = (),
    source_issues: Sequence[SourceIssue] = (),
    tags: Sequence[str] = (),
    emit_signals: bool = True,
    run: SignalScoutRun | None = None,
    idempotency_key: str | None = None,
    created_by_id: int | None = None,
    proposed_reviewer_count: int | None = None,
    reviewer_outcome: str | None = None,
    funded_report_id: uuid.UUID | None = None,
) -> PersistedScoutReport:
    """Author a `SignalReport` directly plus its backing signal rows, in one report-owning transaction.

    The Postgres report row (with `signal_count`/`total_weight` set to match the supplied signals) is
    written inside `transaction.atomic()`. The backing signal rows are emitted to Kafka *after* the
    block commits — never inside it — so a rolled-back report never leaves orphan signals pointing at
    a `report_id` that doesn't exist. This function owns its transaction boundary; do not wrap it in an
    outer atomic block (that would defer the commit and the emits past your control).

    `created_by_id` marks a report a project member filed by hand. The row is stored `user_authored`,
    which keeps automatic start off for the report's whole life, and its backing signals carry the
    `user_authored` source product so the inbox does not label it as a scout's.

    `status` is the status the report is born at. It defaults to READY (the custom-agent precedent);
    the safety/actionability judge (`judge.py`) is what chooses READY vs SUPPRESSED vs PENDING_INPUT
    and passes the resolved status here. `safety` / `actionability`, when provided, are written as the
    report's status artefacts (the same `safety_judgment` / `actionability_judgment` types the pipeline
    writes) so the verdict that set the status is auditable on the report, not just implicit in it.

    `repo_selection` / `priority` / `suggested_reviewers`, when provided, are written as the same
    status artefacts a pipeline report carries (`repo_selection` / `priority_judgment` /
    `suggested_reviewers`). They are what `auto_start.maybe_autostart_from_report_artefacts` reads to
    open a draft PR — the autostart hook itself is fired by the caller *after* this returns (never
    in-txn, since it spawns a Task), so the `suggested_reviewers` append opts out of the model's
    autostart re-evaluation hook, mirroring `create_custom_agent_ready_report`.

    `charts`, when supplied, become the report's `charts` — the queries the inbox renders on it.
    Unlike the autostart inputs they're written whatever the judged status, so a suppressed report
    keeps the exhibits behind it for whoever reviews the suppression.

    `brief`, when supplied, is the report's one-line lead (see `report_brief.py`). A blank brief is
    stored as null, the same as one the caller left out.

    `suggested_prompts`, when supplied, become the prompts (questions or next-step actions) the
    inbox offers above the report's "Ask AI" box. Written on the same terms as `charts`, and for
    the same reason.

    `tags`, when supplied, become the report's slug tags through `set_report_tags`, in the same
    transaction as the report.

    `links`, when supplied, become the report's typed `report_link` rows. They are written in the
    same transaction as the report, so the link gates in `auto_start` see them when the caller
    fires autostart. A link that `add_log` rejects rolls back the whole report and raises
    `InvalidScoutReportError`.

    `source_issues`, when supplied, become the report's `source_issue` rows in the same transaction.
    A report born READY then comments a link on each issue after commit, when the team opted into
    the GitHub writeback (`source_issues.append_source_issues`). When an open report already names
    one of the issues, the call raises `SourceIssueAlreadyReportedError` carrying that report and
    writes nothing, unless `links` links that report as separate work
    (`source_issues.SEPARATE_REPORT_LINK_KINDS`). The check holds a lock per issue until commit, so
    two concurrent calls for one issue cannot both create a report.

    `idempotency_key`, when supplied, is stored on the report under a per-team unique index, so one
    key can only ever author one report. A call whose key a report already holds raises
    `ScoutReportAlreadyEmittedError` carrying that report, and writes nothing — the emit path turns
    that into the first report's result. Callers that pass no key keep the old behavior: every call
    authors a report.

    `emit_signals` gates whether the backing observations are written to `document_embeddings`. It
    defaults to True; callers pass False for a report the safety judge marked unsafe (born SUPPRESSED)
    so the adversarial-looking descriptions are never indexed — an unsafe report's signals must not
    become semantic-search candidates or matching context for unrelated signals, mirroring how the
    pipeline buffer drops unsafe signals before grouping. The report row still records the authored
    `signal_count`/`total_weight`; it just stays invisible with no indexed evidence.
    """
    validate_scout_report(title, summary, signals)
    stored_brief = _validated_brief(brief) or None
    if batch_error := chart_batch_error(charts):
        raise InvalidScoutReportError(batch_error)
    if batch_error := metric_batch_error(metrics):
        raise InvalidScoutReportError(batch_error)
    prompts = normalize_suggested_prompts(suggested_prompts)
    if batch_error := suggested_prompts_batch_error(prompts):
        raise InvalidScoutReportError(batch_error)
    # Defense-in-depth: refuse to author against a run another team owns, so the tally write below
    # can't corrupt a foreign team's `emitted_report_ids`. The harness tool already gates this with
    # `_assert_team_owns_run`; this guards a future direct caller that bypasses it (mirrors `emit`).
    if run is not None and run.team_id != team_id:
        raise RuntimeError(f"create_scout_report: team {team_id} does not own run {run.id} (team {run.team_id})")
    if run is not None and run.skill_name == FIRST_REPORT_SCOUT:
        idempotency_key = first_report_idempotency_key(team_id)

    document_ids = [s.document_id or str(uuid.uuid4()) for s in signals]
    total_weight = sum(s.weight for s in signals)

    report_id = str(funded_report_id or uuid.uuid4())
    assignment = ReviewerRules(team=Team.objects.get(id=team_id), report_id=report_id)
    source_product = SignalSourceProduct.USER_AUTHORED.value if created_by_id is not None else SOURCE_PRODUCT
    try:
        with transaction.atomic():
            if source_issues:
                _refuse_reported_source_issues(
                    team_id=team_id, source_issues=source_issues, links=links, idempotency_key=idempotency_key
                )
            report = SignalReport(
                id=report_id,
                team_id=team_id,
                self_driving_funding=direct_report_funding_snapshot(team_id),
                status=status,
                title=title,
                summary=summary,
                brief=stored_brief,
                scout_idempotency_key=idempotency_key,
                user_authored=created_by_id is not None,
                created_by_id=created_by_id,
                triggering_signal_id=document_ids[0],
                signal_count=len(signals),
                total_weight=total_weight,
                charts=[chart.model_dump(mode="json") for chart in charts],
                metrics=[metric.model_dump(mode="json") for metric in metrics],
                suggested_prompts=prompts,
                # Born directly in a user-visible status without passing through transition_to (which
                # stamps this for pipeline reports), so the daily report limit counts it from creation.
                first_visible_at=(
                    timezone.now() if status in (SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT) else None
                ),
            )
            if emit_signals:
                # The backing signals reach ClickHouse after this commit, so the ready event cannot read their source yet.
                report._known_source_products = [source_product]  # type: ignore[attr-defined]
            report.save(force_insert=True)
            report_id = str(report.id)
            _apply_report_tags(report, tags)
            # Provenance: every authored report carries a note marking it scout-authored, attributed to
            # the scout's task. This keeps an agentic report auditable as NOT pipeline-generated (a
            # concern raised by edit_report's any-report reach) and gives it a non-empty work log so it
            # isn't evidence-less in the UI. Written in-txn with the report so the two never diverge.
            SignalReportArtefact.append(
                team_id=team_id,
                report_id=report_id,
                content=user_report_provenance() if created_by_id is not None else scout_report_provenance(run),
                attribution=attribution,
                reevaluate_autostart=False,
            )
            # Link the authoring scout run itself as a `task_run` artefact, so the report's Runs section
            # and activity log can surface the scout's transcript — without it the run is only visible as
            # an anonymous "by agent" byline on the rows above. Written in-txn for the same no-divergence
            # reason as the note; skipped when the run isn't bridged to a resolvable task.
            if run is not None and attribution.task_id is not None:
                SignalReportArtefact.add_log(
                    team_id=team_id,
                    report_id=report_id,
                    content=scout_task_run_content(run, attribution.task_id),
                    attribution=attribution,
                )
            # The judge verdicts that set `status`, recorded as the report's status artefacts so the
            # decision is auditable on the report (and so the inbox derives the same actionability/safety
            # state a pipeline report would). Written in-txn with the report for the same no-divergence reason.
            if safety is not None:
                SignalReportArtefact.append_status(
                    team_id=team_id, report_id=report_id, content=safety, attribution=attribution
                )
            if actionability is not None:
                SignalReportArtefact.append_status(
                    team_id=team_id, report_id=report_id, content=actionability, attribution=attribution
                )
            # Autostart inputs (mirroring `create_custom_agent_ready_report`): the repo the fix lands in,
            # the priority, and the suggested reviewers. The reviewers append opts out of the autostart
            # re-eval hook — autostart is fired explicitly by the caller after commit, never in-txn.
            if repo_selection is not None:
                SignalReportArtefact.append_status(
                    team_id=team_id, report_id=report_id, content=repo_selection, attribution=attribution
                )
            if priority is not None:
                SignalReportArtefact.append_status(
                    team_id=team_id, report_id=report_id, content=priority, attribution=attribution
                )
            for link in links:
                try:
                    SignalReportArtefact.add_log(
                        team_id=team_id,
                        report_id=report_id,
                        content=link,
                        attribution=attribution,
                        write_path=ReportLinkWritePath.EMIT,
                    )
                except ArtefactContentValidationError as err:
                    raise InvalidScoutReportError(str(err))
            append_source_issues(team_id=team_id, report_id=report_id, issues=source_issues, attribution=attribution)
            reviewers_written = (
                suggested_reviewers is not None and bool(suggested_reviewers.root)
            ) or assignment.enabled
            if reviewers_written:
                artefact = SignalReportArtefact.append_status(
                    team_id=team_id,
                    report_id=report_id,
                    content=suggested_reviewers or SuggestedReviewers(root=[]),
                    attribution=attribution,
                    implementation_authorization=ImplementationAuthorization(mode="reviewer")
                    if created_by_id is None
                    else None,
                    reviewer_proposal=ReviewerProposal(expected_state=ReviewerState(), source="scout"),
                    reevaluate_autostart=False,
                )
                suggested_reviewers = SuggestedReviewers.model_validate_json(artefact.content)
            # Every surfaced report counts, with or without reviewers, so the share of routed reports
            # has the same denominator whichever assignment flags the team has. on_commit, not
            # inline: telemetry must not fire for a rolled-back report, and it must still fire when
            # the post-commit signal emits below fail (they propagate).
            if reviewers_written or status in (SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT):
                stored = suggested_reviewers.root if reviewers_written and suggested_reviewers is not None else []
                transaction.on_commit(
                    partial(
                        capture_suggested_reviewers_resolved,
                        team_id=team_id,
                        report_id=report_id,
                        github_logins=[entry.github_login for entry in stored if entry.github_login],
                        user_uuids=[entry.user_uuid for entry in stored if entry.user_uuid and not entry.github_login],
                        source="user_authored" if created_by_id is not None else "scout",
                        proposed_count=proposed_reviewer_count,
                        reviewer_outcome=reviewer_outcome,
                        report_status=str(status),
                    )
                )
            # In-txn and before the signal emits below: the autostart gate reads authorship from this
            # tally, so a report must never commit without it, and a failed Kafka emit must not skip it.
            if run is not None:
                _record_report_emit(team_id=team_id, run_id=run.id, report_id=report_id)
    except IntegrityError:
        # A concurrent emit of the same emission won the race, so this transaction rolled back. Hand
        # its report back: the loser is a retry, and it wants the twin it just avoided creating.
        existing = (
            find_scout_report_by_idempotency_key(team_id=team_id, idempotency_key=idempotency_key)
            if idempotency_key is not None
            else None
        )
        if existing is None:
            raise
        logger.info(
            "signals_scout.emit_report: idempotency key already held",
            extra={"team_id": team_id, "report_id": existing.report_id},
        )
        raise ScoutReportAlreadyEmittedError(existing) from None

    # Committed: now emit the backing signals (unless suppressed-unsafe — see `emit_signals`).
    # Sequential (not on_commit) so the call is observable and so a Kafka failure surfaces to the
    # caller rather than being swallowed by a commit hook.
    if emit_signals:
        # Stamp the authoring scout onto every backing signal so the inbox can render "Scout · <name>"
        # on the evidence card + header, matching the emit_signal path. `run` is the single place the
        # skill_name is available (bound signals otherwise ship empty extra, see `_build_signals`).
        skill_name = run.skill_name if run is not None else None
        for signal, document_id in zip(signals, document_ids):
            _emit_bound_signal(
                team_id=team_id,
                report_id=report_id,
                signal=signal,
                document_id=document_id,
                skill_name=skill_name,
                source_product=source_product,
            )

    logger.info(
        "signals_scout.emit_report: created",
        extra={"team_id": team_id, "report_id": report_id, "signal_count": len(signals)},
    )
    return PersistedScoutReport(
        report_id=report_id,
        signal_count=len(signals),
        total_weight=total_weight,
        signal_document_ids=document_ids,
    )


def _apply_report_tags(report: SignalReport, tags: Sequence[str]) -> bool:
    try:
        return set_report_tags(report, list(tags))
    except ValueError as err:
        raise InvalidScoutReportError(str(err))


def set_scout_report_tags(*, team_id: int, report_id: str, tags: Sequence[str]) -> bool:
    """Replace an existing report's tags (the `edit_report` tags path).

    Team-scoped fail-closed. `tags` is the full set, so an empty sequence clears the tags except the
    reference tags, which `set_report_tags` keeps. A caller that means "leave them alone" does not
    call this. Returns whether the stored set changed.
    """
    _validate_report_id(report_id)
    with transaction.atomic():
        report = (
            SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).only("id", "tags").first()
        )
        if report is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        return _apply_report_tags(report, tags)


def scout_report_tags_in_use(*, team_id: int) -> list[str]:
    """The team's report tags, most used first, so a scout reuses a slug instead of coining a twin.

    Counts the tags on the team's newest reports. The limit applies before any filter, so the read
    walks at most `_TAGS_IN_USE_REPORT_SAMPLE` entries of the `(team, created_at)` index whatever
    the team's history looks like. Deleted and suppressed reports do not count: a suppressed report
    failed the safety judge, so its tags must not reach other scouts' prompts. A stored value that is
    not already a valid slug is skipped, and so is a reference tag, which names one object rather than
    a category. Ties sort by slug, so the list is stable across runs.
    """
    rows = (
        SignalReport.objects.filter(team_id=team_id)
        .order_by("-created_at")
        .values_list("status", "tags")[:_TAGS_IN_USE_REPORT_SAMPLE]
    )
    hidden = {SignalReport.Status.DELETED, SignalReport.Status.SUPPRESSED}
    counts = Counter(
        tag
        for status, tags in rows
        if status not in hidden
        for tag in tags
        if slugify_tag(tag) == tag and not is_reference_tag(tag)
    )
    return sorted(counts, key=lambda tag: (-counts[tag], tag))[:MAX_TAGS_IN_USE]


def _refuse_reported_source_issues(
    *, team_id: int, source_issues: Sequence[SourceIssue], links: Sequence[ReportLink], idempotency_key: str | None
) -> None:
    """Raise when an open report already names one of the issues. Runs inside the report transaction.

    The key is checked again under the lock: a retry that waited for the first call's commit finds the
    report its own emission authored, and that report names the same issues."""
    lock_source_issues(team_id=team_id, issues=source_issues)
    if idempotency_key is not None:
        existing = find_scout_report_by_idempotency_key(team_id=team_id, idempotency_key=idempotency_key)
        if existing is not None:
            raise ScoutReportAlreadyEmittedError(existing)
    reported = reported_source_issue(team_id=team_id, issues=source_issues, links=links)
    if reported is not None:
        issue, report = reported
        raise SourceIssueAlreadyReportedError(
            issue, ExistingScoutReport(report_id=str(report.id), status=SignalReport.Status(report.status))
        )


def find_scout_report_by_idempotency_key(*, team_id: int, idempotency_key: str) -> ExistingScoutReport | None:
    """The report an emit key already authored for this team, or None when the key is unused."""
    row = (
        SignalReport.objects.filter(team_id=team_id, scout_idempotency_key=idempotency_key)
        .values_list("id", "status")
        .first()
    )
    if row is None:
        return None
    report_id, report_status = row
    return ExistingScoutReport(report_id=str(report_id), status=SignalReport.Status(report_status))


def get_scout_report_title(*, team_id: int, report_id: str) -> str | None:
    """Team-scoped title lookup, for the edit-path event telemetry: an edit that doesn't rewrite the
    title still needs the report's effective title to classify the lifecycle event (self-improvement
    vs finding). Returns None when the report doesn't exist for the team — telemetry is best-effort,
    so this never raises."""
    return SignalReport.objects.filter(team_id=team_id, id=report_id).values_list("title", flat=True).first()


def get_scout_report_capture_snapshot(*, team_id: int, report_id: str) -> dict[str, JsonValue] | None:
    from products.signals.backend.serializers import (  # noqa: PLC0415 -- report serializers import the scout service
        SignalReportSerializer,
    )

    _validate_report_id(report_id)
    report = (
        SignalReport.objects.filter(team_id=team_id, id=report_id).exclude(status=SignalReport.Status.DELETED).first()
    )
    if report is None:
        return None
    document = TypeAdapter(dict[str, JsonValue]).validate_json(
        JSONRenderer().render(SignalReportSerializer(report).data)
    )
    document["corroboration_count"] = report.corroboration_count or 0
    document["content_revision_count"] = report.content_revision_count or 0
    return document


def get_scout_report_decision_contents(*, team_id: int, report_id: str) -> dict[str, JsonValue]:
    _validate_report_id(report_id)
    contents: dict[str, JsonValue] = {}
    for kind, model in (
        ("actionability_judgment", ActionabilityAssessment),
        ("priority_judgment", PriorityAssessment),
    ):
        assessment = SignalReportArtefact.latest_content(team_id=team_id, report_id=report_id, model=model)
        if assessment is not None:
            contents[kind] = assessment.model_dump(mode="json")
    return contents


def scout_report_exists(*, team_id: int, report_id: str) -> bool:
    """Team-scoped existence check for the edit path's pre-judge gate. Validates the id shape the way
    the write paths do, so a malformed id is a caller error rather than an uncaught 500. A cost gate
    only — the write paths keep their own fail-closed resolution under their transactions."""
    _validate_report_id(report_id)
    return SignalReport.objects.filter(team_id=team_id, id=report_id).exists()


def missing_link_targets(*, team_id: int, links: Sequence[ReportLink]) -> list[str]:
    """The link targets that name no live report in this team, in the order the caller gave them.

    For the emit path's pre-judge gate: a new report has no incoming links, so a dead or foreign target
    is the only link check the write can fail. A cost gate only — `add_log` re-checks every link under
    the team's link lock."""
    target_ids = list(dict.fromkeys(link.report_id for link in links))
    if not target_ids:
        return []
    live = {
        str(report_id)
        for report_id in SignalReport.objects.filter(team_id=team_id, id__in=target_ids)
        .exclude(status=SignalReport.Status.DELETED)
        .values_list("id", flat=True)
    }
    return [target_id for target_id in target_ids if target_id not in live]


def get_scout_report_signal_count(*, team_id: int, report_id: str) -> int | None:
    """Team-scoped signal-count lookup, for the edit path's pre-judge evidence cap. Returns None when
    the report doesn't exist for the team. A cost gate only — `append_report_evidence` re-checks the
    cap under the report lock."""
    return SignalReport.objects.filter(team_id=team_id, id=report_id).values_list("signal_count", flat=True).first()


def get_scout_report_status(*, team_id: int, report_id: str) -> SignalReport.Status | None:
    """Team-scoped status lookup, for the edit path's Slack-delivery gate: only a surfaced report may
    have its content pushed to a configured destination, matching emit. Returns None when the report
    doesn't exist for the team."""
    value = SignalReport.objects.filter(team_id=team_id, id=report_id).values_list("status", flat=True).first()
    return SignalReport.Status(value) if value is not None else None


def get_content_revision_count(*, team_id: int, report_id: str) -> int:
    """Team-scoped read of the report's running content-revision total, so an edit that doesn't itself
    revise content (a note, a reviewer change, a restatement) can still echo the running total the
    scout reasons about the cap with. Returns 0 when the counter is null or the report doesn't exist
    for the team; `record_content_revision` is what mutates it."""
    value = (
        SignalReport.objects.filter(team_id=team_id, id=report_id)
        .values_list("content_revision_count", flat=True)
        .first()
    )
    return value if value is not None else 0


def prepare_scout_supersession(
    *, team_id: int, report_id: str, title: str | None, summary: str | None
) -> ImplementationResearchContext:
    report = SignalReport.objects.filter(team_id=team_id, id=report_id).first()
    if (
        report is None
        or (report.content_revision_count or 0) >= MAX_SCOUT_CONTENT_REVISIONS
        or not ((title is not None and title != report.title) or (summary is not None and summary != report.summary))
    ):
        return NO_IMPLEMENTATION_CONTEXT
    context = research_implementation_context(team_id, report_id)
    if not context.candidates:
        raise InvalidScoutReportError("Could not verify an implementation PR to replace. Retry the edit.")
    return context


def update_scout_report(
    *,
    team_id: int,
    report_id: str,
    title: str | None = None,
    summary: str | None = None,
    attribution: ArtefactAttribution | None = None,
    reviewed: bool = False,
) -> list[str]:
    """Rewrite an existing report's `title`/`summary` in place (the `edit_report` content path).

    Team-scoped fail-closed: a `report_id` the team doesn't own raises, never silently no-ops. Returns
    the modified field names. Title/summary edits are best-effort authorship — the pipeline may later
    re-research and overwrite them (decision #6); that is documented in the scout-facing contract.

    `reviewed=True` means the caller ran the safety judge over the full document this save leaves
    behind — both `title` and `summary` as they will be stored (the `edit_report` tool path on a full
    rewrite) — so the save re-embeds the report instead of retracting its embedding. Callers must not
    set it for a partial edit: the stored other half may itself be unreviewed, and re-embedding would
    republish it. The default keeps unjudged callers fail-closed. A reviewed rewrite that changes
    nothing still saves, marked for re-indexing: re-sending the stored document through the judge is
    the recovery route for an embedding an earlier unreviewed edit tombstoned.

    When `attribution` is supplied and the content actually changes, a typed `title_change` /
    `summary_change` artefact is appended to the report's work log for each edited field, recording the
    value before and after — the same shape the human PATCH path writes. `edit_report` can target ANY
    inbox report (pipeline-authored included), so a core-content rewrite must leave a durable,
    attributable, machine-readable trail, not just a silent field mutation.
    """
    if title is None and summary is None:
        return []
    _validate_report_id(report_id)
    validate_scout_report_text("title", title)
    validate_scout_report_text("summary", summary)

    with transaction.atomic():
        report = SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).first()
        if report is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        # Captured before the in-place mutation so each edit artefact carries the value before and after.
        old_title, old_summary = report.title, report.summary
        updated_fields = report.update_authored_content(title=title, summary=summary)
        if updated_fields:
            if not reviewed:
                # Agent-authored text that the safety judge has not seen; the report's existing verdict
                # was reached on the text this edit replaces. Marking the save retracts the report's
                # embedding rather than indexing unreviewed content under a stale approval (see
                # receivers.py).
                report._unreviewed_edit = True  # type: ignore[attr-defined]
            report.save(update_fields=updated_fields)
            if attribution is not None:
                edit_artefacts: list[TitleChange | SummaryChange] = []
                if "title" in updated_fields:
                    edit_artefacts.append(TitleChange(old_title=old_title, new_title=report.title))
                if "summary" in updated_fields:
                    edit_artefacts.append(SummaryChange(old_summary=old_summary, new_summary=report.summary))
                for content in edit_artefacts:
                    SignalReportArtefact.add_log(
                        team_id=team_id,
                        report_id=report_id,
                        content=content,
                        attribution=attribution,
                    )
        elif reviewed and title is not None and summary is not None:
            # A judged rewrite to the exact stored document: nothing changes in Postgres, but the
            # embedding row may be a tombstone from an earlier unreviewed edit, and only a save marked
            # as re-indexable lets the receiver restore it (see receivers.py). The receiver cannot see
            # whether the row is live, so this spends one re-embed of identical text when it was — a
            # judged re-send is rare, and a supersede write is cheap. No change artefacts, and
            # `updated_at` stays out of the save: nothing changed, so the report must not jump the
            # inbox's recency ordering or read as edited.
            report._reviewed_reindex = True  # type: ignore[attr-defined]
            report.save(update_fields=["title", "summary"])

    logger.info(
        "signals_scout.edit_report: content updated",
        extra={"team_id": team_id, "report_id": report_id, "fields": updated_fields},
    )
    return updated_fields


@frozen
class AppendedNote:
    """What one `append_report_note` call did to the report."""

    report_id: str
    # Counts only explicit corroborations so substantive notes never consume the cap.
    corroboration_count: int
    # Only confirmations marked as having no new information may discard their text.
    collapsed: bool


def append_report_note(
    *,
    team_id: int,
    report_id: str,
    note: str,
    attribution: ArtefactAttribution,
    author: str | None = None,
    corroboration_only: bool = False,
) -> AppendedNote:
    """Append a free-form `note` artefact to an existing report (the `edit_report` annotate path).

    Team-scoped fail-closed: a `report_id` the team doesn't own raises. `edit_report` can target ANY
    inbox report (decision #2), pipeline-authored ones included, so the note is attributed (to the
    scout's task) to keep the edit auditable and distinguishable from pipeline output.

    Only explicit corroborations count towards `MAX_SCOUT_REPORT_NOTES`. Free-form notes can carry
    recovery details or new evidence, so they must remain in the work log regardless of that cap.

    The report row is locked for the read-then-increment so two runs appending at once cannot both
    read the same count. The count is written with a queryset update so `updated_at` stays put — a
    scout re-confirming a report has not changed it, and bumping the timestamp would reorder the
    inbox and, on the pipeline side, read as the report still moving.
    """
    if not note or not note.strip():
        raise InvalidScoutReportError("note must not be empty")
    _validate_report_id(report_id)
    with transaction.atomic():
        # Existence is the team-scoped gate; the artefact append itself is keyed by report_id.
        existing = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values("corroboration_count")
            .first()
        )
        if existing is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        previous_count = existing["corroboration_count"] or 0
        collapsed = corroboration_only and previous_count >= MAX_SCOUT_REPORT_NOTES
        corroboration_count = previous_count + int(corroboration_only)
        if corroboration_only:
            SignalReport.objects.filter(team_id=team_id, id=report_id).update(corroboration_count=corroboration_count)
        if not collapsed:
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(note=note, author=author),
                attribution=attribution,
            )
    logger.info(
        "signals_scout.edit_report: note appended",
        extra={
            "team_id": team_id,
            "report_id": report_id,
            "corroboration_count": corroboration_count,
            "collapsed": collapsed,
        },
    )
    return AppendedNote(report_id=report_id, corroboration_count=corroboration_count, collapsed=collapsed)


def append_report_links(
    *,
    team_id: int,
    report_id: str,
    links: Sequence[ReportLink],
    attribution: ArtefactAttribution,
) -> int:
    """Write typed, directed `report_link` artefacts on an existing report, returning how many landed.

    Team-scoped fail-closed like every other edit path: a `report_id` the team does not own raises.
    `add_log` enforces the link's own invariants (no self-link, a live target in the same team, no
    cycle of one kind) and raises `ArtefactContentValidationError`, which is re-raised as an
    `InvalidScoutReportError` so the scout tool answers with its own error shape.

    Written one at a time rather than in bulk, because the cycle check has to see each link the
    previous one added. A batch that links A to B and B to A is rejected on the second link.
    """
    _validate_report_id(report_id)
    if not links:
        return 0
    with transaction.atomic():
        if not SignalReport.objects.filter(team_id=team_id, id=report_id).exists():
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        for link in links:
            try:
                SignalReportArtefact.add_log(
                    team_id=team_id,
                    report_id=report_id,
                    content=link,
                    attribution=attribution,
                    write_path=ReportLinkWritePath.EDIT,
                )
            except ArtefactContentValidationError as err:
                raise InvalidScoutReportError(str(err))
    logger.info(
        "signals_scout.edit_report: links appended",
        extra={"team_id": team_id, "report_id": report_id, "link_count": len(links)},
    )
    return len(links)


def append_report_source_issues(
    *,
    team_id: int,
    report_id: str,
    source_issues: Sequence[SourceIssue],
    attribution: ArtefactAttribution,
) -> int:
    """Record the source issues an existing report does not hold yet, returning how many landed.

    Additive like `append_report_links`: an issue the report already names is skipped, so a retried
    edit writes nothing and comments on nothing. Only the new issues get a writeback comment.
    """
    _validate_report_id(report_id)
    if not source_issues:
        return 0
    with transaction.atomic():
        if not SignalReport.objects.filter(team_id=team_id, id=report_id).exists():
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        written = append_source_issues(
            team_id=team_id, report_id=report_id, issues=source_issues, attribution=attribution
        )
    return len(written)


SCOUT_PULL_REQUEST_LINK_AGENT = "PostHog scout"


def decided_report_repository(report_id: str) -> str | None:
    """The report's stored repository when it is a decision, or None.

    A selection that is not `autostart_eligible` does not count, because that is the set
    `_refresh_inferred_repository` re-derives from rewritten text after an edit commits.
    """
    selection = persisted_repo_selection(report_id)
    if selection is None or not selection.autostart_eligible:
        return None
    return selection.repository


def _linked_pull_request_keys(team_id: int, report_id: str) -> set[tuple[str, int]]:
    return set(
        SignalReportArtefact.objects.filter(
            team_id=team_id, report_id=report_id, pull_request__isnull=False
        ).values_list("pull_request__repository", "pull_request__number")
    )


def resolve_scout_report_pull_requests(
    *, team_id: int, report_id: str, pull_request_urls: Sequence[str], report_repository: str | None
) -> list[PullRequestDetails]:
    """Read the GitHub state of the pull requests the report does not link yet.

    Call it before the edit transaction opens, because each pull request costs one GitHub API call. A
    pull request the report already links is skipped here, so a retried edit makes no GitHub calls.

    `report_repository` is the decided repository the report targets once the edit lands. A link changes the
    report's inbox status, so only a pull request in that repository, in a state GitHub confirmed, is
    accepted. An `unknown` state is refused rather than stored, because a stored link is never looked up
    again and would leave the report unresolved for good. A pull request closed without merging is
    refused too: it is not a fix, and linking it could only suppress the report.
    """
    _validate_report_id(report_id)
    if not pull_request_urls:
        return []
    if not report_repository:
        raise InvalidScoutReportError(
            "pull requests can only be linked to a report with a decided repository; set `repository` in the same edit"
        )
    linked = _linked_pull_request_keys(team_id, report_id)
    details: list[PullRequestDetails] = []
    for url in pull_request_urls:
        parsed = GitHubIntegrationBase.parse_pull_request_url(url)
        if parsed is None:
            raise InvalidScoutReportError(f"pull request {url!r} is not a GitHub pull request URL")
        if parsed.repository.lower() != report_repository.lower():
            raise InvalidScoutReportError(
                f"pull request {url!r} is not in the report's repository {report_repository!r}"
            )
        if (parsed.repository.lower(), parsed.number) in linked:
            continue
        try:
            pull_request = _pull_request_details(team_id, url)
        except InvalidPullRequestUrl as err:
            raise InvalidScoutReportError(f"pull request {url!r}: {err}")
        if pull_request.state == SignalReportPullRequest.State.UNKNOWN:
            raise InvalidScoutReportError(
                f"pull request {url!r} could not be read from GitHub; retry later, or check that the team's "
                "GitHub integration covers the repository"
            )
        if pull_request.state == SignalReportPullRequest.State.CLOSED:
            raise InvalidScoutReportError(
                f"pull request {url!r} was closed without merging, so it does not fix the report"
            )
        details.append(pull_request)
    return details


def link_scout_report_pull_requests(
    *,
    team_id: int,
    report_id: str,
    pull_requests: Sequence[PullRequestDetails],
    attribution: ArtefactAttribution,
) -> int:
    """Link pull requests to an existing report, returning how many the report did not link before.

    Additive and deduplicated by repository and number, like `append_report_source_issues`. A link
    makes the pull request part of the report's completion: the report resolves when every linked pull
    request is closed or merged and at least one merged, which `apply_report_completion` checks at once
    and the GitHub webhook checks again on each later state change.

    The link holds no claim and starts no reviewer side effects. A scout links a pull request that a
    person or another agent opened, so marking it ready for review, labelling it, or assigning its
    reviewers would change work that the scout does not own.

    The stored link is attributed as an external agent with no task. Later workers read that
    attribution, not this call's arguments: a task or system link gets reviewer assignment on each
    webhook refresh and is closed when the report is suppressed or snoozed. Neither may touch a pull
    request the scout did not open.
    """
    from products.signals.backend.tasks import (
        refresh_linked_pull_request_state,  # noqa: PLC0415 - keeps the Celery task module off this module's import path
    )

    _validate_report_id(report_id)
    if not pull_requests:
        return 0
    with transaction.atomic():
        report = SignalReport.objects.select_for_update(no_key=True).filter(team_id=team_id, id=report_id).first()
        if report is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        # The GitHub lookup ran before this lock, so a concurrent edit may have repointed the report since.
        # An earlier write of this same edit is already visible here, so its own `repository` still counts.
        repository = decided_report_repository(report_id)
        for pr in pull_requests:
            if repository is None or pr.repository != repository.lower():
                raise InvalidScoutReportError(
                    f"pull request {pr.url!r} is not in the report's repository {repository!r}; "
                    "the report's repository changed during this edit"
                )
        # Read again under the report lock, so two concurrent edits that name one pull request link it once.
        linked = _linked_pull_request_keys(team_id, report_id)
        new = {(pr.repository, pr.number): pr for pr in pull_requests if (pr.repository, pr.number) not in linked}
        for _, pr in sorted(new.items()):
            stored = link_pull_request(
                report=report, details=pr, actor=attribution, claim_id=None, notify_reviewers=False
            )
            SignalReportArtefact.objects.filter(
                team_id=team_id, report_id=report_id, pull_request_id=stored.id, claim_id__isnull=True
            ).filter(actor_kind__in=[SignalActorKind.TASK, SignalActorKind.SYSTEM]).update(
                actor_kind=SignalActorKind.AGENT, actor_agent=SCOUT_PULL_REQUEST_LINK_AGENT, task_id=None
            )
            if stored.state != SignalReportPullRequest.State.MERGED:
                transaction.on_commit(
                    partial(refresh_linked_pull_request_state.delay, team_id, stored.url), robust=True
                )
        if new:
            apply_report_completion(report)
    logger.info(
        "signals_scout.edit_report: pull requests linked",
        extra={"team_id": team_id, "report_id": report_id, "pull_request_count": len(new)},
    )
    return len(new)


def record_content_revision(*, team_id: int, report_id: str) -> int:
    """Count one scout rewrite of a report's title or summary and return the report's new total.

    Kept out of `update_scout_report` so the field list that call returns stays the report's
    presentation fields, which is what the edit echoes back to the scout. Locked and written the
    same way as `append_report_note` above, and for the same reasons.
    """
    _validate_report_id(report_id)
    with transaction.atomic():
        existing = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values("content_revision_count")
            .first()
        )
        if existing is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        content_revision_count = (existing["content_revision_count"] or 0) + 1
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(content_revision_count=content_revision_count)
    return content_revision_count


def record_implementation_decision(
    *,
    team_id: int,
    report_id: str,
    supersede: bool,
    updated_fields: list[str],
    attribution: ArtefactAttribution,
    implementation_context: ImplementationResearchContext,
    author: str | None = None,
    supersede_requested: bool = False,
) -> None:
    """Record what this rewrite means for the report's pull request, as the same
    `implementation_decision` artefact the research agent writes.

    One shape for both producers, so auto-start reads the decision the same way regardless of who
    made it. The reason names the rewrite rather than restating it: the report's new summary is the
    argument, and this artefact only has to say which version of it the open pull request predates.

    Written on every content revision, including the ones that claim nothing. The artefact is
    latest-wins and auto-start re-reads it from paths a scout never sees (a reviewer edit, a later
    research pass), so leaving an old `supersede=True` standing after a rewrite that made no such
    claim would let one of those paths open a replacement off a decision nobody made.

    `supersede_requested` is the caller's ask, `supersede` the policy answer to it. They part company
    past the revision cap, where the reason has to say the cap refused the claim: reading the refusal
    back as "the fix did not change" states the scout's judgment backwards, in the one entry a
    reviewer opens to find out why no replacement started.
    """
    fields = " and ".join(sorted(set(updated_fields) & {"title", "summary"})) or "content"
    who = author or "A scout"
    blocked_reason: Literal["revision_limit"] | None = (
        "revision_limit" if supersede_requested and not supersede else None
    )
    if supersede:
        reason = (
            f"{who} rewrote the report's {fields}. "
            "The open pull request was built from the version before that rewrite."
        )
    elif supersede_requested:
        reason = (
            f"{who} rewrote the report's {fields} and asked to replace the open pull request. "
            f"Only a report's first {MAX_SCOUT_CONTENT_REVISIONS} rewrites can do that, "
            "so the pull request stays open."
        )
    else:
        reason = f"{who} rewrote the report's {fields} without changing what the fix should be."
    report = SignalReport.objects.get(team_id=team_id, id=report_id)
    context_matches = (
        implementation_context.run_count == report.run_count
        and implementation_context.started_at == report.last_run_at
        and implementation_context.content_revision_count + 1 == report.content_revision_count
    )
    if supersede and (not context_matches or not implementation_context.candidates):
        raise InvalidScoutReportError("The implementation context changed before the edit was saved. Retry the edit.")
    # A research pass writes the report's title and summary as it leaves IN_PROGRESS, and that write
    # moves none of the fields `decision_matches_report` compares. A claim recorded before it would
    # still read as current afterwards, against content the scout never assessed.
    if supersede and report.status != SignalReport.Status.READY:
        raise InvalidScoutReportError(
            "The report's content is not settled yet. Retry the edit once the report is ready."
        )
    decision = SignalReportArtefact.append_status(
        team_id=team_id,
        report_id=report_id,
        content=ImplementationDecision(
            supersede=supersede,
            reason=reason,
            targets=list(implementation_context.candidates) if supersede and context_matches else [],
            research_run_count=report.run_count,
            research_started_at=report.last_run_at,
            content_revision_count=report.content_revision_count or 0,
            blocked_reason=blocked_reason,
        ),
        attribution=attribution,
    )
    if supersede:
        SignalReportArtefact.append_status(
            team_id=team_id,
            report_id=report_id,
            content=ImplementationDispatch(decision_id=decision.id, source_skill=author),
            attribution=ArtefactAttribution.system(),
        )


def append_report_evidence(
    *,
    team_id: int,
    report_id: str,
    signals: Sequence[ScoutReportSignal],
    attribution: ArtefactAttribution,
    author: str | None = None,
) -> list[str]:
    """Add backing signal rows to an existing report (the `edit_report` evidence path).

    Additive, the way a note is: the supplied observations join the ones the report already carries
    instead of replacing them. `signal_count` and `total_weight` move with them, because the inbox
    card, the Slack context line and the ranking features read those columns — leaving them stale
    would show fewer signals than the evidence rail renders.

    Team-scoped fail-closed like `append_report_note`, and capped: emit plus every append share
    `MAX_REPORT_SIGNALS`, checked under the report lock so two concurrent appends cannot both pass.
    A deleted report is refused under the same lock.

    Returns the ClickHouse `document_id`s to write, in input order. Only the Postgres side runs here.
    The caller emits the rows with `emit_appended_report_evidence` AFTER the edit commits, so a
    rolled-back edit never leaves orphan signals bound to the report — the rule `create_scout_report`
    follows for the same reason.
    """
    if not signals:
        raise InvalidScoutReportError("append_report_evidence needs at least one observation")
    _validate_report_id(report_id)
    document_ids = [signal.document_id or str(uuid.uuid4()) for signal in signals]
    appended_weight = sum(signal.weight for signal in signals)

    with transaction.atomic():
        stored = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values_list("signal_count", "status")
            .first()
        )
        if stored is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        stored_count, stored_status = stored
        # Deletion tombstones every signal row bound to the report, so a live row appended after that
        # supersedes the tombstone and pulls later pipeline signals back into the dead group. The
        # grouping pipeline declines to move a deleted report's counters for the same reason, and the
        # embedding receiver drops its document write. Checked under the lock, so a deletion that
        # commits while this call runs still blocks the append.
        if stored_status == SignalReport.Status.DELETED:
            raise InvalidScoutReportError(f"report {report_id} is deleted; evidence cannot be appended")
        if stored_count + len(signals) > MAX_REPORT_SIGNALS:
            raise InvalidScoutReportError(
                f"report {report_id} holds {stored_count} signals; appending {len(signals)} "
                f"exceeds the {MAX_REPORT_SIGNALS} cap"
            )
        # `F()` rather than a read-modify-write on the locked row: the counters are also bumped by the
        # grouping pipeline when a pipeline signal matches this report, outside this lock.
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(
            signal_count=F("signal_count") + len(signals),
            total_weight=F("total_weight") + appended_weight,
            updated_at=timezone.now(),
        )
        SignalReportArtefact.add_log(
            team_id=team_id,
            report_id=report_id,
            content=NoteArtefact(note=_evidence_edit_note(len(signals)), author=author),
            attribution=attribution,
        )

    logger.info(
        "signals_scout.edit_report: evidence appended",
        extra={"team_id": team_id, "report_id": report_id, "count": len(signals)},
    )
    return document_ids


def emit_appended_report_evidence(
    *,
    team_id: int,
    report_id: str,
    signals: Sequence[ScoutReportSignal],
    document_ids: Sequence[str],
    skill_name: str | None = None,
) -> None:
    """Write the rows `append_report_evidence` reserved, once the edit has committed.

    Sequential rather than an `on_commit` hook, mirroring `create_scout_report`: a broker failure
    surfaces to the caller instead of being swallowed."""
    for signal, document_id in zip(signals, document_ids):
        _emit_bound_signal(
            team_id=team_id, report_id=report_id, signal=signal, document_id=document_id, skill_name=skill_name
        )


def set_report_charts(
    *,
    team_id: int,
    report_id: str,
    charts: Sequence[ReportChart],
    attribution: ArtefactAttribution | None = None,
    author: str | None = None,
) -> bool:
    """Replace an existing report's charts (the `edit_report` chart path).

    Team-scoped fail-closed like `append_report_note`. `charts` is the full set the report should
    show, the way `summary` is the whole summary — a caller passing one chart is left with one, not
    with one added to whatever was there. An empty sequence is therefore a real write that clears the
    report's charts; a caller that means "leave them alone" does not call this at all.

    Returns whether the stored charts actually changed. `edit_report` is non-idempotent, so the same
    call can arrive twice; without this the caller counts a re-send of the charts already stored as an
    edit and notifies the report's destination a second time about nothing.

    Locked and compared against what is stored, like the title/summary path, so the audit note below
    records a real replacement. When `attribution` is supplied the note goes on the report's work log:
    the charts are reader-visible content, `edit_report` can target any inbox report, and a rewrite of
    what a report shows needs the same attributable trail its title and summary get.
    """
    _validate_report_id(report_id)
    if batch_error := chart_batch_error(charts):
        raise InvalidScoutReportError(batch_error)
    payload = [chart.model_dump(mode="json") for chart in charts]

    with transaction.atomic():
        stored = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values_list("charts", flat=True)
            .first()
        )
        if stored is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        if stored == payload:
            logger.info(
                "signals_scout.edit_report: charts unchanged",
                extra={"team_id": team_id, "report_id": report_id, "count": len(charts)},
            )
            return False
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(
            charts=payload,
            updated_at=timezone.now(),
        )
        if attribution is not None:
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(note=_chart_edit_note(len(charts)), author=author),
                attribution=attribution,
            )

    logger.info(
        "signals_scout.edit_report: charts set",
        extra={"team_id": team_id, "report_id": report_id, "count": len(charts)},
    )
    return True


def _report_metrics_unchanged(stored: object, payload: list[dict[str, object]]) -> bool:
    """Whether the stored metrics already equal `payload`, tolerant of datetime serialization.

    The refresh worker overwrites `value_at` with `measured_at.isoformat()` (a `+00:00` offset),
    while this module writes the pydantic `Z` form, so a raw dict comparison would treat an unchanged
    re-send of a refreshed metric as an edit and break `edit_report` idempotency. Re-serialize the
    stored rows through ReportMetric to canonicalize both sides before comparing. A row that no
    longer parses — legacy or malformed — can't be proven equal, so the set counts as changed and is
    rewritten cleanly.
    """
    if stored == payload:
        return True
    if not isinstance(stored, list) or len(stored) != len(payload):
        return False
    try:
        canonical = [ReportMetric.model_validate(row).model_dump(mode="json") for row in stored]
    except ValidationError:
        return False
    return canonical == payload


def set_report_metrics(
    *,
    team_id: int,
    report_id: str,
    metrics: Sequence[ReportMetric],
    attribution: ArtefactAttribution | None = None,
    author: str | None = None,
) -> bool:
    """Replace a report's typed impact metrics, preserving edit idempotency and attribution."""
    _validate_report_id(report_id)
    if batch_error := metric_batch_error(metrics):
        raise InvalidScoutReportError(batch_error)
    payload = [metric.model_dump(mode="json") for metric in metrics]

    with transaction.atomic():
        stored = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values_list("metrics", flat=True)
            .first()
        )
        if stored is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        if _report_metrics_unchanged(stored, payload):
            logger.info(
                "signals_scout.edit_report: metrics unchanged",
                extra={"team_id": team_id, "report_id": report_id, "count": len(metrics)},
            )
            return False
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(
            metrics=payload,
            updated_at=timezone.now(),
        )
        if attribution is not None:
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(note=_metric_edit_note(len(metrics)), author=author),
                attribution=attribution,
            )

    logger.info(
        "signals_scout.edit_report: metrics set",
        extra={"team_id": team_id, "report_id": report_id, "count": len(metrics)},
    )
    return True


def set_report_suggested_prompts(
    *,
    team_id: int,
    report_id: str,
    suggested_prompts: Sequence[str],
    attribution: ArtefactAttribution | None = None,
    author: str | None = None,
) -> bool:
    """Replace an existing report's suggested prompts (the `edit_report` prompt path).

    The same contract `set_report_charts` has, one level down: team-scoped fail-closed, the sequence
    is the full set the report should offer rather than an addition, and an empty sequence is a real
    write that takes the prompts down. A caller that means "leave them alone" does not call this.

    Returns whether the stored set actually changed, so a re-send of what is already there doesn't
    count as an edit and notify the report's destination a second time about nothing. Compared after
    normalizing, since a prompt that differs only in trailing whitespace is the same prompt.
    """
    _validate_report_id(report_id)
    payload = normalize_suggested_prompts(suggested_prompts)
    if batch_error := suggested_prompts_batch_error(payload):
        raise InvalidScoutReportError(batch_error)

    with transaction.atomic():
        stored = (
            SignalReport.objects.select_for_update()
            .filter(team_id=team_id, id=report_id)
            .values_list("suggested_prompts", flat=True)
            .first()
        )
        if stored is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        if stored == payload:
            logger.info(
                "signals_scout.edit_report: suggested prompts unchanged",
                extra={"team_id": team_id, "report_id": report_id, "count": len(payload)},
            )
            return False
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(
            suggested_prompts=payload,
            updated_at=timezone.now(),
        )
        if attribution is not None:
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(note=_suggested_prompts_edit_note(len(payload)), author=author),
                attribution=attribution,
            )

    logger.info(
        "signals_scout.edit_report: suggested prompts set",
        extra={"team_id": team_id, "report_id": report_id, "count": len(payload)},
    )
    return True


def _validated_brief(brief: str | None) -> str | None:
    """The brief as it is stored, or None when the caller sent none. Blank normalizes to an empty string.

    The report tools leave out a brief past the bound before this runs (`repair_report_brief`), so the
    refusal here guards a direct caller of the service."""
    if brief is None:
        return None
    normalized = normalize_report_brief(brief)
    if len(normalized) > MAX_REPORT_BRIEF_LENGTH:
        raise InvalidScoutReportError(f"brief exceeds {MAX_REPORT_BRIEF_LENGTH} chars ({len(normalized)})")
    return normalized


def set_scout_report_brief(
    *,
    team_id: int,
    report_id: str,
    brief: str,
    attribution: ArtefactAttribution | None = None,
    author: str | None = None,
) -> bool:
    """Replace an existing report's brief (the `edit_report` brief path). An empty string clears it.

    Team-scoped fail-closed like `set_report_suggested_prompts`. Returns whether the stored brief
    changed, so a re-send of the stored brief is not an edit. Written with `update()`, so the save
    receivers do not run: the brief is not part of the report's embedded document.
    """
    _validate_report_id(report_id)
    stored_brief = _validated_brief(brief) or None
    with transaction.atomic():
        existing = (
            SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).values("brief").first()
        )
        if existing is None:
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        if existing["brief"] == stored_brief:
            return False
        SignalReport.objects.filter(team_id=team_id, id=report_id).update(brief=stored_brief, updated_at=timezone.now())
        if attribution is not None:
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(
                    note="Updated the report brief." if stored_brief else "Cleared the report brief.", author=author
                ),
                attribution=attribution,
            )
    logger.info(
        "signals_scout.edit_report: brief set",
        extra={"team_id": team_id, "report_id": report_id, "cleared": stored_brief is None},
    )
    return True


def get_scout_report_brief(*, team_id: int, report_id: str) -> str | None:
    """Team-scoped brief lookup, for the edit result. None when the report has no brief or does not
    exist for the team."""
    return SignalReport.objects.filter(team_id=team_id, id=report_id).values_list("brief", flat=True).first()


def _reviewer_note_label(entry: SuggestedReviewerEntry) -> str:
    """How the audit note names a reviewer: their GitHub login, or their display name / uuid when
    they have none. The note is read by humans, so a login-less reviewer needs something legible."""
    if entry.github_login:
        return entry.github_login
    return entry.github_name or f"user {entry.user_uuid}"


def _merge_forward_reviewer_evidence(*, report_id: str, suggested_reviewers: SuggestedReviewers) -> SuggestedReviewers:
    """Carry evidence from the report's current reviewer list onto a scout-supplied replacement.

    For each supplied reviewer already on the latest `suggested_reviewers` artefact — matched by
    user uuid or GitHub login, so the two rows recognize each other even when they name the person
    by different fields — keep the prior `relevant_commits` and `github_name`, and keep the prior
    `reason` unless the scout supplied one (an explicit new reason wins; a scout cannot clear a
    reason). Unparseable prior entries are ignored — the supplied entry stands as-is."""
    current = (
        SignalReportArtefact.objects.filter(
            report_id=report_id, type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if current is None:
        return suggested_reviewers
    try:
        prior_content = json.loads(current.content)
    except (json.JSONDecodeError, ValueError):
        return suggested_reviewers
    if not isinstance(prior_content, list):
        return suggested_reviewers
    prior_index = ReviewerPayloadIndex.build(prior_content)

    merged: list[SuggestedReviewerEntry] = []
    for entry in suggested_reviewers.root:
        prior = prior_index.get(user_uuid=entry.user_uuid, github_login=entry.github_login)
        if prior is None:
            merged.append(entry)
            continue
        prior_commits = prior.get("relevant_commits")
        safe_commits = (
            [
                {**commit, "reason": bounded_reviewer_reason(commit.get("reason")) or ""}
                if isinstance(commit, dict)
                else commit
                for commit in prior_commits
            ]
            if isinstance(prior_commits, list)
            else []
        )
        candidate = {
            "github_login": entry.github_login,
            "user_uuid": entry.user_uuid,
            "github_name": entry.github_name if entry.github_name is not None else prior.get("github_name"),
            "relevant_commits": entry.relevant_commits or safe_commits,
            "reason": entry.reason if entry.reason is not None else bounded_reviewer_reason(prior.get("reason")),
            # Owner provenance is recomputed from the live `LLMSkillOwner` set on every
            # reviewers-setting edit, so the fresh entry's flag wins — OR-ing in the prior value
            # would keep a former owner, re-added as a normal reviewer, excluded from autostart
            # identity selection on stale evidence. `source_skill` is the fresh stamp too: dropping
            # it here would strip the atomic provenance from exactly the entries a scout re-picks,
            # leaving autostart's owner exclusion resting on the best-effort tally alone.
            "is_skill_owner": entry.is_skill_owner,
            "source_skill": entry.source_skill,
            # The supplied entry's own value, which is False for a fresh scout pick. A stored entry sent
            # back unchanged (`add_scout_report_reviewers`) keeps the flags that bar it from the
            # autostart identity.
            "is_research_selected": entry.is_research_selected,
            "is_default_owner": entry.is_default_owner,
        }
        try:
            merged.append(SuggestedReviewerEntry.model_validate(candidate))
        except ValidationError:
            # Malformed prior evidence (e.g. hand-crafted commits) must not fail the edit.
            merged.append(entry)
    return SuggestedReviewers(root=merged)


def set_scout_report_reviewers(
    *,
    team_id: int,
    report_id: str,
    suggested_reviewers: SuggestedReviewers,
    attribution: ArtefactAttribution,
    author: str | None = None,
    proposal: ReviewerProposal | None = None,
    service: ReviewerRules | None = None,
) -> bool:
    """Apply a scout's selection with the report's saved reviewer corrections."""
    _validate_report_id(report_id)
    service = service or ReviewerRules(team=Team.objects.get(id=team_id), report_id=report_id)
    if not suggested_reviewers.root and not service.enabled and service.read().state.corrections_id is None:
        return False
    with transaction.atomic():
        SignalReport.objects.select_for_update().get(team_id=team_id, id=report_id)
        snapshot = service.read()
        outcome_reason = (proposal.outcome_reason or "").strip() if proposal is not None else ""
        clearing = proposal is not None and proposal.outcome == "no_suitable_owner" and not suggested_reviewers.root
        if clearing and snapshot.reviewers and not outcome_reason:
            raise ReviewerClearNeedsReason(
                "Kept the current reviewers: give reviewer_outcome_reason to clear them with no_suitable_owner."
            )
        merged = _merge_forward_reviewer_evidence(report_id=report_id, suggested_reviewers=suggested_reviewers)
        previous = snapshot.state.reviewers_id
        artefact = SignalReportArtefact.append_status(
            team_id=team_id,
            report_id=report_id,
            content=merged,
            attribution=attribution,
            implementation_authorization=ImplementationAuthorization(mode="reviewer"),
            reviewer_proposal=proposal,
            reevaluate_autostart=False,
        )
        if artefact.id == previous:
            return False
        applied = SuggestedReviewers.model_validate_json(artefact.content)
        reviewer_labels = [_reviewer_note_label(entry) for entry in applied.root]
        note = (
            f"Cleared suggested reviewers: {outcome_reason}"
            if clearing and outcome_reason and not applied.root
            else f"Set suggested reviewers: {', '.join(reviewer_labels)}"
        )
        SignalReportArtefact.add_log(
            team_id=team_id,
            report_id=report_id,
            content=NoteArtefact(note=note, author=author),
            attribution=attribution,
        )
        transaction.on_commit(
            partial(
                capture_suggested_reviewers_resolved,
                team_id=team_id,
                report_id=report_id,
                github_logins=[entry.github_login for entry in applied.root if entry.github_login],
                user_uuids=[entry.user_uuid for entry in applied.root if entry.user_uuid and not entry.github_login],
                source="scout_edit",
                proposed_count=len(suggested_reviewers.root),
                reviewer_outcome=proposal.outcome if proposal is not None else "selected",
            )
        )
    return True


def add_scout_report_reviewers(
    *,
    team_id: int,
    report_id: str,
    additions: Sequence[SuggestedReviewerEntry],
    max_reviewers: int,
    attribution: ArtefactAttribution,
    author: str | None = None,
    service: ReviewerRules | None = None,
) -> bool:
    """Add reviewers the report does not hold yet after its current ones, up to `max_reviewers`.

    The current list is read under the report lock and sent back as the expected state, so the write
    goes through the report's saved reviewer corrections like any scout selection: a person's removal
    or confirmed list still wins. A report whose stored reviewers are invalid is left for a person.
    """
    _validate_report_id(report_id)
    service = service or ReviewerRules(team=Team.objects.get(id=team_id), report_id=report_id)
    with transaction.atomic():
        SignalReport.objects.select_for_update().get(team_id=team_id, id=report_id)
        snapshot = service.read()
        if snapshot.invalid_reviewers:
            return False
        current = snapshot.reviewers
        room = max(0, max_reviewers - len(current))
        added = [entry for entry in additions if not contains_reviewer(current, entry)][:room]
        if not added:
            return False
        return set_scout_report_reviewers(
            team_id=team_id,
            report_id=report_id,
            suggested_reviewers=SuggestedReviewers(root=[*current, *added]),
            attribution=attribution,
            author=author,
            proposal=ReviewerProposal(expected_state=snapshot.state, source="scout_edit"),
            service=service,
        )


def set_scout_report_repository(
    *,
    team_id: int,
    report_id: str,
    repository: str | None,
    attribution: ArtefactAttribution,
    author: str | None = None,
) -> bool:
    """Replace an existing report's `repo_selection` artefact (latest-wins) — the `edit_report`
    repository path. `repository` is a validated `owner/repo`, or None to land the report without a
    draft PR. Returns whether the stored selection actually changed.

    This is the correction path for a misrouted report: a report that surfaced against the wrong
    codebase can be repointed in place, instead of the scout filing a duplicate. A scout naming the
    repository is a decision like the one `create_scout_report` records at emit, so the selection is
    `autostart_eligible` the same way, and a later content rewrite does not overturn it.

    Team-scoped fail-closed: a `report_id` the team doesn't own raises. `edit_report` can target ANY
    inbox report, so the change is attributed (to the scout's task) and an audit note is logged,
    keeping it auditable and distinguishable from pipeline output.

    The append opts out of the model's autostart re-eval hook (`reevaluate_autostart=False`); the
    caller (`_do_edit_report`) fires `maybe_autostart_from_report_artefacts` after this returns —
    never in-txn, since it spawns a Task — mirroring the reviewer path above.
    """
    _validate_report_id(report_id)
    selection = RepoSelectionResult(repository=repository, reason=SCOUT_REPOSITORY_REASON)
    with transaction.atomic():
        # The lock is the team-scoped gate AND serializes this against a concurrent selection write,
        # so an interleaved correction isn't lost.
        if not SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).exists():
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        # Compared under the lock like the chart / metric / prompt setters above. `edit_report` is
        # non-idempotent, so the same correction can arrive twice, and a re-send would leave a second
        # "Set repository" note on the work log and re-run autostart for a target that never moved.
        # The whole selection is compared rather than the repository alone: a selection inferred from
        # the report's own text names the same repository with `autostart_eligible=False`, and a scout
        # naming it is the decision that lifts it, so that correction must still land.
        previous = persisted_repo_selection(report_id)
        selection.research_context = previous.research_context if previous is not None else None
        if previous == selection:
            logger.info(
                "signals_scout.edit_report: repository unchanged",
                extra={"team_id": team_id, "report_id": report_id, "repository": repository},
            )
            return False
        SignalReportArtefact.append_status(
            team_id=team_id,
            report_id=report_id,
            content=selection,
            attribution=attribution,
            reevaluate_autostart=False,
        )
        SignalReportArtefact.add_log(
            team_id=team_id,
            report_id=report_id,
            content=NoteArtefact(
                note=f"Set repository: {repository}" if repository else "Cleared the repository",
                author=author,
            ),
            attribution=attribution,
        )
    logger.info(
        "signals_scout.edit_report: repository set",
        extra={"team_id": team_id, "report_id": report_id, "repository": repository},
    )
    return True


def set_scout_report_decision(
    *,
    team_id: int,
    report_id: str,
    actionability: ActionabilityAssessment | None,
    priority: PriorityAssessment | None,
    attribution: ArtefactAttribution,
    author: str | None = None,
) -> list[str]:
    """Replace an existing report's `actionability_judgment` and/or `priority_judgment` status
    artefacts (latest-wins) — the `edit_report` work-decision path. Returns the names of the
    decisions that changed (`actionability`, `priority`).

    These are the artefacts auto-start reads to decide whether a report opens a draft PR, so a scout
    whose judgment changed (new evidence, an escalated incident, a fix that landed) corrects them in
    place instead of leaving the report routed on a stale call. The report's status does not move:
    an edit must never be a way to take down a report someone else authored.

    Team-scoped fail-closed: a `report_id` the team doesn't own raises. Each change is attributed to
    the scout's task and logged as a work-log note, so the decision stays auditable. The appends opt
    out of the model's autostart re-eval hook; the caller fires auto-start after the edit commits.
    """
    _validate_report_id(report_id)
    changed: list[str] = []
    with transaction.atomic():
        # The lock is the team-scoped gate and serializes this against a concurrent decision write.
        if not SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).exists():
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        # Compared under the lock: `edit_report` is non-idempotent, and a re-send must not log a
        # second note or re-run auto-start for a decision that did not move.
        if actionability is not None and actionability != SignalReportArtefact.latest_content(
            team_id=team_id, report_id=report_id, model=ActionabilityAssessment
        ):
            SignalReportArtefact.append_status(
                team_id=team_id, report_id=report_id, content=actionability, attribution=attribution
            )
            addressed = "already addressed" if actionability.already_addressed else "not yet addressed"
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(
                    note=f"Set actionability: {actionability.actionability.value} ({addressed})", author=author
                ),
                attribution=attribution,
            )
            changed.append("actionability")
        if priority is not None and priority != SignalReportArtefact.latest_content(
            team_id=team_id, report_id=report_id, model=PriorityAssessment
        ):
            SignalReportArtefact.append_status(
                team_id=team_id, report_id=report_id, content=priority, attribution=attribution
            )
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=NoteArtefact(note=f"Set priority: {priority.priority.value}", author=author),
                attribution=attribution,
            )
            changed.append("priority")
    logger.info(
        "signals_scout.edit_report: decision set",
        extra={"team_id": team_id, "report_id": report_id, "fields": changed},
    )
    return changed


def set_scout_report_inferred_repository(
    *,
    team_id: int,
    report_id: str,
    repository: str,
    attribution: ArtefactAttribution,
) -> None:
    """Replace the report's `repo_selection` artefact with a repository read out of its own content.

    Only for the inferred selection `emit_report` writes for a report that never asked for a PR, so
    the result is stamped `autostart_eligible=False` here rather than trusted from the caller — this
    entry point must not be able to mint a selection that opens a PR on its own.

    Team-scoped fail-closed: a `report_id` the team doesn't own raises. The append opts out of the
    model's autostart re-eval hook, since a target the report merely links is not a reason to act.
    """
    _validate_report_id(report_id)
    with transaction.atomic():
        if not SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).exists():
            raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
        previous = persisted_repo_selection(report_id)
        SignalReportArtefact.append_status(
            team_id=team_id,
            report_id=report_id,
            content=RepoSelectionResult(
                repository=repository,
                reason=INFERRED_REPOSITORY_REASON,
                autostart_eligible=False,
                research_context=previous.research_context if previous is not None else None,
            ),
            attribution=attribution,
            reevaluate_autostart=False,
        )
    logger.info(
        "signals_scout.edit_report: inferred repository refreshed",
        extra={"team_id": team_id, "report_id": report_id, "repository": repository},
    )


def soft_delete_scout_signal(
    *,
    team_id: int,
    report_id: str,
    document_id: str,
    description: str,
    timestamp: datetime,
    source_id: str,
    weight: float = SCOUT_SIGNAL_WEIGHT,
    extra: dict | None = None,
) -> None:
    """Soft-delete a backing signal by re-emitting its `document_id` with `metadata.deleted=True`.

    The embeddings table is a ReplacingMergeTree keyed on `document_id`; re-emitting the same id with a
    later `inserted_at` supersedes the live row. The original `timestamp` is preserved (the table
    partitions on it) so the tombstone lands in the same partition as the row it replaces — matching
    how the grouping pipeline soft-deletes stale signals on a deleted report.

    Team-scoped fail-closed, like the other edit paths: validate the `report_id` and confirm the team
    owns it before emitting the tombstone, so a caller with a foreign `report_id` + known `document_id`
    can't soft-delete another tenant's backing signal.
    """
    _validate_report_id(report_id)
    if not SignalReport.objects.filter(team_id=team_id, id=report_id).exists():
        raise InvalidScoutReportError(f"report {report_id} not found for team {team_id}")
    async_to_sync(submit_signal_metadata_updates)(
        team_id=team_id,
        signal_ids=[document_id],
        change=SignalMetadataChange(deleted=True, expected_report_id=report_id),
    )


def _emit_bound_signal(
    *,
    team_id: int,
    report_id: str,
    signal: ScoutReportSignal,
    document_id: str,
    skill_name: str | None = None,
    source_product: str = SOURCE_PRODUCT,
) -> None:
    """Write one backing signal row to `document_embeddings`, mirroring `assign_and_emit_signal_activity`
    minus the matcher. `report_id` in metadata is what binds it to the report on the read side.

    `skill_name`, when set, is merged into the signal's `extra` so the read side knows which scout
    authored the finding (the inbox renders it as "Scout · <name>")."""
    extra = {**signal.extra, "skill_name": skill_name} if skill_name else signal.extra
    metadata = _signal_metadata(
        report_id=report_id,
        source_id=signal.source_id,
        weight=signal.weight,
        extra=extra,
        source_product=source_product,
    )
    emit_embedding_request(
        content=signal.description,
        team_id=team_id,
        product=_EMBEDDING_PRODUCT,
        document_type=_EMBEDDING_DOCUMENT_TYPE,
        rendering=_EMBEDDING_RENDERING,
        document_id=document_id,
        models=[m.value for m in EmbeddingModelName],
        timestamp=signal.timestamp or timezone.now(),
        metadata=metadata,
    )


def _signal_metadata(
    *, report_id: str, source_id: str, weight: float, extra: dict | None, source_product: str = SOURCE_PRODUCT
) -> dict:
    """The `metadata` JSON for a backing signal row. Keys match the grouping pipeline's so the same
    `JSONExtractString(metadata, ...)` read queries resolve a scout-authored signal identically.
    `match_metadata` is intentionally omitted — these rows never went through the matcher."""
    return {
        "source_product": source_product,
        "source_type": SOURCE_TYPE,
        "source_id": source_id,
        "weight": weight,
        "report_id": report_id,
        "extra": extra or {},
        "remediation": None,
    }


def _record_report_emit(*, team_id: int, run_id: uuid.UUID, report_id: str) -> None:
    """Append `report_id` to the run's `emitted_report_ids` tally so "which reports did this run
    author?" is a column lookup. Unlike `emit._record_emit` this is not best-effort: the autostart
    gate reads the tally to hold back reports a background scout authored. So the caller runs it in
    the report's transaction, and any failure here (run row gone included) rolls the report back
    instead of leaving it without its authoring run. Runs under `select_for_update` so the
    read-modify-write on the JSON list is safe, and scopes the lookup to `team_id` via the fail-closed
    manager so the tally write can never touch a foreign team's run even if the caller's ownership
    guard regresses."""
    run = SignalScoutRun.objects.for_team(team_id).select_for_update().get(pk=run_id)
    run.emitted_report_ids = [*(run.emitted_report_ids or []), report_id]
    run.save(update_fields=["emitted_report_ids"])


def record_report_edit(*, team_id: int, run_id: uuid.UUID, report_id: str) -> None:
    """Append `report_id` to the run's `edited_report_ids` tally so "which reports did this run edit?" is a
    column lookup — the edit-channel counterpart to `_record_report_emit`. Public (unlike its emit
    counterpart) because the edit channel records from the tool layer: one `edit_report` call is one
    logical "run edited this report" event, so `_do_edit_report` calls this across the module boundary
    rather than threading a run through `update_scout_report` / `append_report_note`. Deduped: a run that
    edits the same report twice records it once (the per-edit detail lives in the report's artefact log).
    Best-effort
    and observability only: the edit has already committed by the time this runs, so any failure here is
    swallowed rather than surfaced as a false edit failure. Runs under `select_for_update` so the
    read-modify-write on the JSON list is safe, and scopes the lookup to `team_id` via the fail-closed
    manager so the tally write can never touch a foreign team's run."""
    try:
        with transaction.atomic():
            run = SignalScoutRun.objects.for_team(team_id).select_for_update().filter(pk=run_id).first()
            if run is None:
                logger.warning("signals_scout.edit_report: run %s gone, skipping edit tally", run_id)
                return
            existing = run.edited_report_ids or []
            if report_id in existing:
                return
            run.edited_report_ids = [*existing, report_id]
            run.save(update_fields=["edited_report_ids"])
    except Exception:
        logger.exception("signals_scout.edit_report: failed to record report edit for run %s", run_id)


def record_scout_run_task_artefact(*, team_id: int, report_id: str, run: SignalScoutRun, task_id: str | None) -> None:
    """Link the editing scout run to the report as a `task_run` artefact — the edit-channel
    counterpart to the in-txn append in `create_scout_report`. `edit_report` can target ANY inbox
    report (pipeline-authored included), so this is what makes the editing run's transcript reachable
    from the report's work log rather than just an anonymous "by agent" byline.

    Deduped by task: a run that edits the report it authored (or edits the same report twice) records
    the link once — the artefact is an association, not a per-edit log entry (that detail lives in the
    note/status artefacts the edit itself appends). Best-effort like the run tallies: the edit has
    already committed by the time this runs, so a failure here is swallowed rather than surfaced as a
    false edit failure. No-ops when the run isn't bridged to a resolvable task (`task_id` is None).
    """
    if task_id is None:
        return
    try:
        with transaction.atomic():
            # The artefact log has no uniqueness constraint, so serialize the check-then-append under
            # the report row lock — concurrent edits from the same run would otherwise both pass the
            # exists() check and double-write the association.
            if not SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).first():
                return
            # The `task_id` column mirrors the content's task id on every signals-pipeline `task_run`
            # artefact (they're attributed to the task they record), so it doubles as the dedupe key.
            if SignalReportArtefact.objects.filter(
                team_id=team_id,
                report_id=report_id,
                type=SignalReportArtefact.ArtefactType.TASK_RUN,
                task_id=task_id,
            ).exists():
                return
            SignalReportArtefact.add_log(
                team_id=team_id,
                report_id=report_id,
                content=scout_task_run_content(run, task_id),
                attribution=ArtefactAttribution.from_task(task_id),
            )
    except Exception:
        logger.exception(
            "signals_scout.edit_report: failed to record scout task_run artefact",
            extra={"team_id": team_id, "report_id": report_id, "run_id": str(run.id)},
        )


def scout_task_run_content(run: SignalScoutRun, task_id: str) -> TaskRunArtefact:
    return TaskRunArtefact(
        task_id=task_id,
        run_id=str(run.task_run_id) if run.task_run_id else None,
        product=SIGNALS_PRODUCT,
        type=TASK_RUN_TYPE_SCOUT,
    )


def scout_report_provenance(run: SignalScoutRun | None) -> NoteArtefact:
    return NoteArtefact(
        note=(
            f"Authored directly by the `{run.skill_name}` Signals scout via emit_report."
            if run
            else "Authored directly by a Signals scout via emit_report."
        ),
        author=run.skill_name if run else "signals_scout",
    )


def user_report_provenance() -> NoteArtefact:
    return NoteArtefact(note="Filed directly by a project member through the report API.", author="user")


def validate_scout_report(title: str, summary: str, signals: Sequence[ScoutReportSignal]) -> None:
    if not title or not title.strip():
        raise InvalidScoutReportError("title must not be empty")
    if not summary or not summary.strip():
        raise InvalidScoutReportError("summary must not be empty")
    if not signals:
        raise InvalidScoutReportError("a report must be backed by at least one signal")
    if len(signals) > MAX_REPORT_SIGNALS:
        raise InvalidScoutReportError(f"report has {len(signals)} signals, max is {MAX_REPORT_SIGNALS}")
    for signal in signals:
        if not signal.description or not signal.description.strip():
            raise InvalidScoutReportError("every backing signal must have a non-empty description")
        if signal.weight < 0.0:
            raise InvalidScoutReportError(f"signal weight must be non-negative, got {signal.weight}")
    # Reject duplicate caller-supplied `document_id`s. The embeddings table is a ReplacingMergeTree
    # keyed on `document_id`, so two rows sharing one id would collapse to one — the report would claim
    # `signal_count=N` while a read resolves fewer. Unset ids are generated fresh and never collide.
    supplied_ids = [s.document_id for s in signals if s.document_id is not None]
    if len(supplied_ids) != len(set(supplied_ids)):
        raise InvalidScoutReportError("backing signals must have unique document_ids")


def validate_scout_report_text(field_name: str, value: str | None) -> None:
    if value is not None and not value.strip():
        raise InvalidScoutReportError(f"{field_name} must not be empty when provided")


def _chart_edit_note(count: int) -> str:
    if count == 0:
        return "Removed the report's charts via edit_report."
    return f"Replaced report charts ({count}) via edit_report."


def _metric_edit_note(count: int) -> str:
    if count == 0:
        return "Removed the report's impact metrics via edit_report."
    return f"Replaced report impact metrics ({count}) via edit_report."


def _evidence_edit_note(count: int) -> str:
    return f"Appended {count} evidence item{'s' if count != 1 else ''} via edit_report."


def _suggested_prompts_edit_note(count: int) -> str:
    if count == 0:
        return "Removed the report's suggested prompts via edit_report."
    return f"Replaced report suggested prompts ({count}) via edit_report."


def _validate_report_id(report_id: str) -> None:
    """Reject a malformed `report_id` at the service boundary with a caller error, so the later
    `id=report_id` filter doesn't raise Django's UUID `ValidationError` as an uncaught 500. Covers
    both the DRF path (CharField) and the async Temporal path, which don't go through a UUID field."""
    try:
        uuid.UUID(str(report_id))
    except (ValueError, AttributeError, TypeError):
        raise InvalidScoutReportError(f"report_id is not a valid UUID: {report_id!r}")
