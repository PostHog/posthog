"""Close inbox reports that had no activity for two weeks, together with their open pull requests.

A report stays in the inbox until somebody dismisses or resolves it, so reports and draft pull
requests that nobody will return to pile up. The sweep moves such a report to SUPPRESSED with the
`inactive` dismissal reason. The dismissal receiver then closes the pull request, so the sweep
holds no GitHub logic of its own.

Activity is read from what already records it, so no write path has to remember to report it:

- the report row itself, which changes when a signal joins it or research rewrites it;
- the artefact log, where scouts, agents, and people leave their work;
- the action rows, which record that a person opened or rated the report;
- the linked pull requests, which change on every GitHub webhook event for them.
"""

import time
import random
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

import structlog
from prometheus_client import Counter

from posthog.exceptions_capture import capture_exception

from products.signals.backend.artefact_schemas import DISMISSAL_REASON_INACTIVE, Dismissal
from products.signals.backend.models import ArtefactAttribution, SignalReport, SignalReportAction, SignalReportArtefact

logger = structlog.get_logger(__name__)

REPORT_INACTIVITY_WINDOW = timedelta(days=14)

# A project created from this instant has the sweep on until its team turns it off. An older
# project holds reports and pull requests that were inactive before the sweep existed, and closing
# those is the team's decision, so the sweep stays off there until the team turns it on.
AUTO_CLOSE_DEFAULT_ON_FROM = datetime(2026, 12, 1, tzinfo=UTC)

_OPEN_STATUSES = (SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT)

# Each closed report can close a pull request on GitHub, which notifies everybody who watches it.
# The per-project bound spreads a project's backlog over many runs, so that turning the setting on
# does not close every stale pull request of a repository at once.
SWEEP_TEAM_BATCH_SIZE = 50
SWEEP_BATCH_SIZE = 2000

INACTIVE_REPORTS_CLOSED = Counter(
    "signals_inactive_reports_closed_total",
    "Inbox reports the inactivity sweep closed.",
)


def auto_close_enabled(choice: bool | None, team_created_at: datetime) -> bool:
    """Whether the sweep covers a project, from its stored choice and its creation time."""
    if choice is not None:
        return choice
    return team_created_at >= AUTO_CLOSE_DEFAULT_ON_FROM


def _covered_by_sweep() -> Q:
    """`auto_close_enabled` as a filter on reports. A project with no config row never chose."""
    return Q(team__signal_team_config__auto_close_inactive_reports=True) | Q(
        team__signal_team_config__auto_close_inactive_reports__isnull=True,
        team__created_at__gte=AUTO_CLOSE_DEFAULT_ON_FROM,
    )


def _inactive_reports(cutoff: datetime) -> QuerySet[SignalReport]:
    recent_work = SignalReportArtefact.objects.filter(
        # An edit to an existing entry changes only `updated_at`.
        Q(created_at__gte=cutoff) | Q(updated_at__gte=cutoff),
        report_id=OuterRef("pk"),
    ).exclude(
        # The ranking model rescores every open report on its own schedule.
        type=SignalReportArtefact.ArtefactType.RANKING_SCORE
    )
    recent_attention = SignalReportAction.all_teams.filter(report_id=OuterRef("pk"), last_at__gte=cutoff)
    recent_pull_request_event = SignalReportArtefact.objects.filter(
        report_id=OuterRef("pk"), pull_request__updated_at__gte=cutoff
    )
    return SignalReport.objects.filter(
        _covered_by_sweep(),
        ~Exists(recent_work),
        ~Exists(recent_attention),
        ~Exists(recent_pull_request_event),
        status__in=_OPEN_STATUSES,
        updated_at__lt=cutoff,
        # A person wrote this report to keep track of something, so only a person closes it.
        user_authored=False,
    )


def _close_inactive_report(team_id: int, report_id: UUID, *, cutoff: datetime) -> bool:
    with transaction.atomic():
        # The conditions are read again under the lock, because a signal, a note, a dismissal, or
        # the team turning the setting off can land between the listing and this write. FOR NO KEY
        # UPDATE, because an artefact insert holds KEY SHARE on its report and FOR UPDATE would wait
        # behind it. Only the report row is locked, because the setting sits behind an outer join.
        report = (
            _inactive_reports(cutoff)
            .filter(team_id=team_id, id=report_id)
            .select_for_update(no_key=True, skip_locked=True, of=("self",))
            .first()
        )
        if report is None:
            return False
        updated_fields = report.transition_to(SignalReport.Status.SUPPRESSED)
        report._closed_for_inactivity = True  # type: ignore[attr-defined]
        report.save(update_fields=updated_fields)
        SignalReportArtefact.append_dismissal(
            team_id=team_id,
            report_id=str(report.id),
            content=Dismissal(state="suppressed", reason=DISMISSAL_REASON_INACTIVE),
            attribution=ArtefactAttribution.system(),
        )
    return True


def close_inactive_reports(*, deadline: float) -> int:
    """Close the inactive reports of every covered project. Returns how many reports closed.

    One run leaves work behind when it reaches a bound or the deadline, and the next run continues.
    """
    cutoff = timezone.now() - REPORT_INACTIVITY_WINDOW
    # The report row is the cheapest of the activity checks, so it alone selects the projects. The
    # other checks then run only for the reports of those projects, not for every stale report of
    # every project that the sweep does not cover.
    team_ids = list(
        SignalReport.objects.filter(_covered_by_sweep(), status__in=_OPEN_STATUSES, updated_at__lt=cutoff)
        .values_list("team_id", flat=True)
        .distinct()
    )
    # A fixed order would let the projects at the front use the whole run every time.
    random.shuffle(team_ids)
    closed = 0

    def out_of_budget() -> bool:
        return closed >= SWEEP_BATCH_SIZE or time.monotonic() >= deadline

    for team_id in team_ids:
        if out_of_budget():
            break
        report_ids = list(
            _inactive_reports(cutoff)
            .filter(team_id=team_id)
            .order_by("updated_at")
            .values_list("id", flat=True)[:SWEEP_TEAM_BATCH_SIZE]
        )
        for report_id in report_ids:
            if out_of_budget():
                break
            try:
                report_closed = _close_inactive_report(team_id, report_id, cutoff=cutoff)
            except Exception as error:
                capture_exception(error, {"team_id": team_id, "report_id": str(report_id)})
                continue
            if report_closed:
                closed += 1
                INACTIVE_REPORTS_CLOSED.inc()
    logger.info("signals.inactive_reports.sweep_finished", closed=closed, teams=len(team_ids))
    return closed
