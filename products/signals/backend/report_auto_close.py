"""Close inbox reports that had no activity for a project's window, together with their open pull requests.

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

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.signals.backend.artefact_schemas import DISMISSAL_REASON_INACTIVE, Dismissal
from products.signals.backend.models import (
    ArtefactAttribution,
    SignalReport,
    SignalReportAction,
    SignalReportArtefact,
    SignalTeamConfig,
)

logger = structlog.get_logger(__name__)

DEFAULT_INACTIVITY_DAYS = 14
# The windows a project can choose. The stored value is a number of days, so a new window needs
# an entry here and no schema change.
SUPPORTED_INACTIVITY_DAYS = (DEFAULT_INACTIVITY_DAYS,)
AUTO_CLOSE_OFF = 0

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
# A run that stops at a bound leaves reports for the next run. A count that keeps growing means
# the backlog arrives faster than the runs clear it, and the bound or the schedule needs to change.
SWEEP_RUNS_STOPPED_AT_BOUND = Counter(
    "signals_inactive_reports_sweep_stopped_at_bound_total",
    "Inactivity sweep runs that stopped at a bound before they reached every project.",
    labelnames=["bound"],
)


def auto_close_after_days(stored: int | None, team_created_at: datetime) -> int:
    """Days without activity before the sweep closes a project's reports. `AUTO_CLOSE_OFF` means never.

    A project that never chose gets the default window when it was created after the cutoff.
    """
    if stored is not None:
        return stored
    return DEFAULT_INACTIVITY_DAYS if team_created_at >= AUTO_CLOSE_DEFAULT_ON_FROM else AUTO_CLOSE_OFF


def inactivity_days_for_team(team_id: int) -> int:
    """The window to name in a message about a report the sweep closed.

    The project can turn the sweep off after the close, and the message still needs a number.
    """
    stored = (
        SignalTeamConfig.objects.filter(team_id=team_id)
        .values_list("auto_close_inactive_reports_after_days", flat=True)
        .first()
    )
    return stored or DEFAULT_INACTIVITY_DAYS


def _covered_by_sweep(days: int) -> Q:
    """`auto_close_after_days(...) == days` as a filter on reports. A project with no config row never chose."""
    chose = Q(team__signal_team_config__auto_close_inactive_reports_after_days=days)
    if days != DEFAULT_INACTIVITY_DAYS:
        return chose
    return chose | Q(
        team__signal_team_config__auto_close_inactive_reports_after_days__isnull=True,
        team__created_at__gte=AUTO_CLOSE_DEFAULT_ON_FROM,
    )


def _windows_in_use() -> set[int]:
    chosen = (
        SignalTeamConfig.objects.filter(auto_close_inactive_reports_after_days__gt=AUTO_CLOSE_OFF)
        .values_list("auto_close_inactive_reports_after_days", flat=True)
        .distinct()
    )
    return {DEFAULT_INACTIVITY_DAYS, *(days for days in chosen if days)}


def _inactive_reports(days: int, now: datetime) -> QuerySet[SignalReport]:
    cutoff = now - timedelta(days=days)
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
        _covered_by_sweep(days),
        ~Exists(recent_work),
        ~Exists(recent_attention),
        ~Exists(recent_pull_request_event),
        status__in=_OPEN_STATUSES,
        updated_at__lt=cutoff,
        # A person wrote this report to keep track of something, so only a person closes it.
        user_authored=False,
    )


def _close_inactive_report(team_id: int, report_id: UUID, *, days: int, now: datetime) -> bool:
    with transaction.atomic():
        # The conditions are read again under the lock, because a signal, a note, a dismissal, or
        # the team changing the setting can land between the listing and this write. FOR NO KEY
        # UPDATE, because an artefact insert holds KEY SHARE on its report and FOR UPDATE would wait
        # behind it. Only the report row is locked, because the setting sits behind an outer join.
        report = (
            _inactive_reports(days, now)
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


@frozen
class _ProjectWindow:
    """A covered project and the days without activity after which its reports close."""

    team_id: int
    days: int


def _projects_with_stale_reports(now: datetime) -> list[_ProjectWindow]:
    """Each covered project that has an old open report."""
    projects: list[_ProjectWindow] = []
    for days in _windows_in_use():
        # The report row is the cheapest of the activity checks, so it alone selects the projects.
        # The other checks then run only for the reports of those projects, not for every stale
        # report of every project that the sweep does not cover.
        team_ids = (
            SignalReport.objects.filter(
                _covered_by_sweep(days), status__in=_OPEN_STATUSES, updated_at__lt=now - timedelta(days=days)
            )
            .values_list("team_id", flat=True)
            .distinct()
        )
        projects.extend(_ProjectWindow(team_id=team_id, days=days) for team_id in team_ids)
    return projects


def _oldest_inactive_report_ids(project: _ProjectWindow, now: datetime) -> list[UUID]:
    return list(
        _inactive_reports(project.days, now)
        .filter(team_id=project.team_id)
        .order_by("updated_at")
        .values_list("id", flat=True)[:SWEEP_TEAM_BATCH_SIZE]
    )


def _exhausted_bound(closed: int, deadline: float) -> str | None:
    if closed >= SWEEP_BATCH_SIZE:
        return "batch_size"
    if time.monotonic() >= deadline:
        return "deadline"
    return None


def close_inactive_reports(*, deadline: float) -> int:
    """Close the inactive reports of every covered project. Returns how many reports closed.

    One run leaves work behind when it reaches a bound or the deadline, and the next run continues.
    """
    now = timezone.now()
    projects = _projects_with_stale_reports(now)
    # A fixed order would let the projects at the front use the whole run every time.
    random.shuffle(projects)
    closed = 0
    stopped_at: str | None = None
    for project in projects:
        stopped_at = _exhausted_bound(closed, deadline)
        if stopped_at:
            break
        for report_id in _oldest_inactive_report_ids(project, now):
            stopped_at = _exhausted_bound(closed, deadline)
            if stopped_at:
                break
            try:
                report_closed = _close_inactive_report(project.team_id, report_id, days=project.days, now=now)
            except Exception as error:
                capture_exception(error, {"team_id": project.team_id, "report_id": str(report_id)})
                continue
            if report_closed:
                closed += 1
                INACTIVE_REPORTS_CLOSED.inc()
        if stopped_at:
            break
    if stopped_at:
        SWEEP_RUNS_STOPPED_AT_BOUND.labels(bound=stopped_at).inc()
    logger.info("signals.inactive_reports.sweep_finished", closed=closed, projects=len(projects), stopped_at=stopped_at)
    return closed
