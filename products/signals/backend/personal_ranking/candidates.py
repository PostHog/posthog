"""The reports a personal ranking considers: a few server-side pools, deduped and capped, with the facts the prompt shows.

Every pool holds only reports tied to the person: routed to them, or claimed by them.

The pools come in the configured order, and a report keeps the position of the first pool that holds it.
That order is the model order: the fallback when the LLM does not rank a report.

A build reads the conflict and CI state of the candidates' open pull requests from GitHub, in one batched call at
batch priority. The read is best effort: a pull request GitHub does not answer for shows no live facts, and a failure
never stops the build.
"""

import datetime
from collections.abc import Mapping, Sequence
from typing import Literal

from django.db.models import Max, QuerySet

import structlog

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models import Team, User
from posthog.models.github_integration_base import PullRequestCiStatus, PullRequestRef
from posthog.models.integration import GitHubIntegration

from products.signals.backend.briefing_reports import (
    SUMMARY_LEAD_LIMIT,
    implementation_pull_request_state,
    report_ids_naming_user,
    reports_for_person,
    summary_lead,
)
from products.signals.backend.implementation_pr import (
    ImplementationPr,
    fetch_implementation_prs_for_reports,
    primary_pull_request,
)
from products.signals.backend.models import AutonomyPriority, SignalReport, SignalReportArtefact, SignalReportAssignment
from products.signals.backend.personal_ranking.config import CandidatePool, PersonalRankingConfig, candidate_pools
from products.signals.backend.pr_ci_status import any_conflicting, pr_ci_statuses_for_references, rollup_ci_status
from products.signals.backend.ranking.access import can_view_inbox_ranking
from products.signals.backend.ranking.report_predictions import ReportPredictions, read_report_predictions
from products.signals.backend.ranking.staleness import EDIT_ARTEFACT_TYPES
from products.signals.backend.report_claims import reports_claimed_for_user
from products.signals.backend.report_lifecycle import report_status_filter
from products.signals.backend.report_priority import latest_report_priorities
from products.signals.backend.signal_metadata import fetch_source_products_for_reports

logger = structlog.get_logger(__name__)

NeedsYouKind = Literal["suggested_reviewer", "claimed", "waiting_on_input"]
# `read` asks GitHub, `unread` leaves the live facts out and says so, `off` has no live facts to read.
PullRequestChecks = Literal["read", "unread", "off"]

EXCLUDED_STATUSES: tuple[str, ...] = (
    SignalReport.Status.RESOLVED,
    SignalReport.Status.SUPPRESSED,
    SignalReport.Status.FAILED,
    SignalReport.Status.CLOSED,
    SignalReport.Status.DELETED,
)
# The priority order is computed here, so the `for_you` pool reads at most this many reports to sort.
_FOR_YOU_SCAN_LIMIT = 300
_TITLE_MAX_CHARS = 200
_OPEN_PULL_REQUEST_STATES = frozenset({SignalReportAssignment.PrState.OPEN, SignalReportAssignment.PrState.DRAFT})


@frozen
class Candidate:
    # `c1` to `cN`, the label the prompt uses in place of the report id.
    ref: str
    report_id: str
    title: str
    summary_lead: str
    status: str
    priority: str | None
    # One of `IMPLEMENTATION_PR_STATES`, or None when the report has no implementation PR.
    pull_request_state: str | None
    source_products: tuple[str, ...]
    scout_name: str | None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    # None when the person cannot see the ranking model's output.
    predictions: ReportPredictions | None
    needs_you: tuple[NeedsYouKind, ...]
    tags: tuple[str, ...]
    # The names of the configured pools that hold the report, in pool order.
    pools: tuple[str, ...]
    # The stored review decision of the primary pull request, while that pull request is open or a draft.
    review_decision: str | None = None
    # Read from GitHub across the report's open pull requests. False when GitHub did not answer.
    pull_request_conflict: bool = False
    pull_request_ci_failing: bool = False
    # False when the report has an open pull request whose live state this read does not know.
    pull_request_checks_known: bool = True


# Compares field by field in declaration order, so the order of the fields is the sort order.
@frozen(order=True)
class _PrioritySortKey:
    priority_rank: int
    status_rank: int
    newest_first: float
    report_id: str


def _priority_rank(priority: str | None) -> int:
    values = list(AutonomyPriority.values)
    return values.index(priority) if priority in values else len(values)


def load_predictions(team_id: int, report_ids: Sequence[str]) -> dict[str, ReportPredictions]:
    """The served predictions of each report, in two queries for the whole set."""
    if not report_ids:
        return {}
    scores = {
        str(artefact.report_id): artefact
        for artefact in SignalReportArtefact.objects.filter(
            team_id=team_id,
            report_id__in=list(report_ids),
            type=SignalReportArtefact.ArtefactType.RANKING_SCORE,
        )
        .order_by("report_id", "-created_at")
        .distinct("report_id")
    }
    edits = {
        str(row["report_id"]): row["latest"]
        for row in SignalReportArtefact.objects.filter(
            team_id=team_id, report_id__in=list(scores), type__in=EDIT_ARTEFACT_TYPES
        )
        .values("report_id")
        .annotate(latest=Max("created_at"))
    }
    return {report_id: read_report_predictions(scores.get(report_id), edits.get(report_id)) for report_id in report_ids}


def _for_you_by_priority(team: Team, user: User, since: datetime.datetime, size: int) -> list[str]:
    """`for_you` reports created since `since`, in the priority order of the inbox list.

    The view sorts in the database. This sorts the few `for_you` reports in Python.
    """
    reports = list(
        reports_for_person(team.id, user)
        .filter(created_at__gte=since)
        .order_by("-updated_at")
        .only("id", "status", "updated_at")[:_FOR_YOU_SCAN_LIMIT]
    )
    if not reports:
        return []
    return priority_order(team.id, reports)[:size]


def priority_order(team_id: int, reports: Sequence[SignalReport]) -> list[str]:
    """Report ids in the priority order the list view gives `sort=priority`."""
    ids = [str(report.id) for report in reports]
    priorities = latest_report_priorities(team_id, ids)

    def sort_key(report: SignalReport) -> _PrioritySortKey:
        report_id = str(report.id)
        return _PrioritySortKey(
            priority_rank=_priority_rank(priorities.get(report_id)),
            status_rank=0 if report.status == SignalReport.Status.READY else 1,
            newest_first=-report.updated_at.timestamp(),
            report_id=report_id,
        )

    return [str(report.id) for report in sorted(reports, key=sort_key)]


def _ids(queryset: QuerySet[SignalReport], size: int) -> list[str]:
    return [str(report_id) for report_id in queryset.values_list("id", flat=True)[:size]]


def _pool_ids(
    team: Team,
    user: User,
    pool: CandidatePool,
    config: PersonalRankingConfig,
    *,
    team_reports: QuerySet[SignalReport],
    now: datetime.datetime,
) -> list[str]:
    match pool.source:
        case "for_you_recommended":
            return _for_you_by_priority(team, user, now - datetime.timedelta(days=config.window_days), pool.size)
        case "for_you_updated":
            return _ids(reports_for_person(team.id, user).order_by("-updated_at", "id"), pool.size)
        case "assigned":
            return _ids(
                team_reports.filter(reports_claimed_for_user(team_id=team.id, user_id=user.id)).order_by(
                    "-updated_at", "id"
                ),
                pool.size,
            )


def _open_team_reports(team: Team) -> QuerySet[SignalReport]:
    # The gate-aware filter, because a `monitoring` report reads as resolved while the monitoring gate is off.
    return SignalReport.objects.filter(team_id=team.id).exclude(
        report_status_filter(EXCLUDED_STATUSES, team_id=team.id)
    )


def _pools(
    team: Team, user: User, config: PersonalRankingConfig, *, now: datetime.datetime
) -> list[tuple[str, list[str]]]:
    team_reports = _open_team_reports(team)
    return [
        (pool.name, _pool_ids(team, user, pool, config, team_reports=team_reports, now=now))
        for pool in candidate_pools(config)
        if pool.size
    ]


def merge_pools(pools: Sequence[tuple[str, Sequence[str]]], max_candidates: int) -> dict[str, list[str]]:
    """Report ids in pool order, each with every pool that holds it, cut to `max_candidates`."""
    merged: dict[str, list[str]] = {}
    for name, report_ids in pools:
        for report_id in report_ids:
            if report_id in merged:
                merged[report_id].append(name)
            elif len(merged) < max_candidates:
                merged[report_id] = [name]
    return merged


def _needs_you(team_id: int, user: User, reports: Sequence[SignalReport]) -> dict[str, tuple[NeedsYouKind, ...]]:
    ids = [str(report.id) for report in reports]
    named = report_ids_naming_user(team_id=team_id, user=user, report_ids=ids)
    claimed = {
        str(report_id)
        for report_id in SignalReport.objects.filter(team_id=team_id, id__in=ids)
        .filter(reports_claimed_for_user(team_id=team_id, user_id=user.id))
        .values_list("id", flat=True)
    }
    result: dict[str, tuple[NeedsYouKind, ...]] = {}
    for report in reports:
        report_id = str(report.id)
        kinds: list[NeedsYouKind] = []
        if report_id in named and report.status == SignalReport.Status.PENDING_INPUT:
            kinds.append("waiting_on_input")
        if report_id in claimed:
            kinds.append("claimed")
        if report_id in named and report.status == SignalReport.Status.READY:
            kinds.append("suggested_reviewer")
        result[report_id] = tuple(kinds)
    return result


def _clean(text: str | None, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def gather_candidates(
    team: Team, user: User, config: PersonalRankingConfig, *, now: datetime.datetime, with_sources: bool = True
) -> list[Candidate]:
    """`with_sources=False` skips the ClickHouse read of each report's source, which only the prompt shows."""
    can_view_ranking = can_view_inbox_ranking(user, team)
    merged = merge_pools(_pools(team, user, config, now=now), config.max_candidates)
    return _load_candidates(
        team,
        user,
        merged,
        can_view_ranking=can_view_ranking,
        with_sources=with_sources,
        pull_request_checks="read" if config.read_pull_request_checks else "off",
    )


def stored_candidates(team: Team, user: User, report_ids: Sequence[str]) -> list[Candidate]:
    """The current facts of the reports a stored list considered, with no pool query, no source read and no GitHub read.

    A plain read serves this list without a pool query, so it applies the pool rules here. A report that closed or
    stopped being this person's drops out, and no new report joins. `pools` is empty, because only a build reads it.
    """
    ids = list(report_ids)
    for_person = reports_for_person(team.id, user).filter(id__in=ids).values_list("id", flat=True)
    claimed = (
        _open_team_reports(team)
        .filter(id__in=ids)
        .filter(reports_claimed_for_user(team_id=team.id, user_id=user.id))
        .values_list("id", flat=True)
    )
    still_theirs = {str(report_id) for report_id in (*for_person, *claimed)}
    return _load_candidates(
        team,
        user,
        {report_id: [] for report_id in ids if report_id in still_theirs},
        can_view_ranking=can_view_inbox_ranking(user, team),
        with_sources=False,
        pull_request_checks="unread",
    )


def _is_open(pull_request: ImplementationPr) -> bool:
    return not pull_request.merged and pull_request.state in _OPEN_PULL_REQUEST_STATES


def _open_references(pull_requests: Sequence[ImplementationPr]) -> list[PullRequestRef]:
    return [
        reference
        for pull_request in pull_requests
        if _is_open(pull_request)
        if (reference := GitHubIntegration.parse_pull_request_url(pull_request.url)) is not None
    ]


def _read_pull_request_checks(
    team_id: int, references: Sequence[PullRequestRef]
) -> dict[PullRequestRef, PullRequestCiStatus]:
    if not references:
        return {}
    try:
        return pr_ci_statuses_for_references(team_id, references, priority=Priority.BATCH)
    except Exception:
        # The live state is context, so a GitHub failure must not stop the ranking. No retry, so it never delays it.
        logger.exception("signals.personal_ranking.pull_request_checks_failed", team_id=team_id)
        return {}


def _load_candidates(
    team: Team,
    user: User,
    merged: Mapping[str, Sequence[str]],
    *,
    can_view_ranking: bool,
    with_sources: bool,
    pull_request_checks: PullRequestChecks,
) -> list[Candidate]:
    if not merged:
        return []
    ids = list(merged)
    by_id = {
        str(report.id): report
        for report in SignalReport.objects.filter(team_id=team.id, id__in=ids).only(
            "id", "team_id", "title", "summary", "status", "created_at", "updated_at", "tags"
        )
    }
    reports = [by_id[report_id] for report_id in ids if report_id in by_id]
    found = [str(report.id) for report in reports]
    priorities = latest_report_priorities(team.id, found)
    pull_requests = fetch_implementation_prs_for_reports(found, team_id=team.id)
    open_references = (
        {report_id: _open_references(prs) for report_id, prs in pull_requests.items()}
        if pull_request_checks != "off"
        else {}
    )
    checks = (
        _read_pull_request_checks(team.id, [ref for refs in open_references.values() for ref in refs])
        if pull_request_checks == "read"
        else {}
    )
    predictions = load_predictions(team.id, found) if can_view_ranking else {}
    needs_you = _needs_you(team.id, user, reports)
    try:
        sources = fetch_source_products_for_reports(team, found) if with_sources else {}
    except Exception:
        # The source is context, so a ClickHouse failure must not stop the ranking.
        logger.exception("signals.personal_ranking.source_products_failed", team_id=team.id)
        sources = {}
    candidates = []
    for index, report in enumerate(reports):
        report_id = str(report.id)
        prs = pull_requests.get(report_id)
        pull_request = primary_pull_request(prs) if prs else None
        references = open_references.get(report_id, [])
        source = sources.get(report_id)
        candidates.append(
            Candidate(
                ref=f"c{index + 1}",
                report_id=report_id,
                title=_clean(report.title, _TITLE_MAX_CHARS),
                summary_lead=summary_lead(report.summary, SUMMARY_LEAD_LIMIT),
                status=report.status,
                priority=priorities.get(report_id),
                pull_request_state=implementation_pull_request_state(pull_request.state, pull_request.merged)
                if pull_request
                else None,
                source_products=tuple(source.source_products) if source else (),
                scout_name=source.scout_name if source else None,
                created_at=report.created_at,
                updated_at=report.updated_at,
                predictions=predictions.get(report_id) if can_view_ranking else None,
                needs_you=needs_you.get(report_id, ()),
                tags=tuple(report.tags or ()),
                pools=tuple(merged[report_id]),
                review_decision=pull_request.review_decision if pull_request and _is_open(pull_request) else None,
                pull_request_conflict=any_conflicting(references, checks),
                pull_request_ci_failing=rollup_ci_status(references, checks) == "failing",
                pull_request_checks_known=all(reference in checks for reference in references),
            )
        )
    return candidates
