"""Which reports are in which spaces."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q

from rest_framework import serializers

from posthog.models import User

from products.signals.backend.models import SignalReport
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceReport

MAX_REPORTS_PER_REQUEST = 100


def add_reports(
    space: SignalSpace,
    *,
    report_ids: Collection[UUID],
    report_team_id: int,
    source: SignalSpaceReport.Source,
    added_by: User | None = None,
) -> None:
    """Put these reports of team `report_team_id` in the space. A report that is already in it stays as it is.

    Raises `SignalSpace.DoesNotExist` when the space was deleted after the caller read it.
    """
    try:
        with transaction.atomic():
            # Locks out a delete of the space until the links commit. NO KEY UPDATE does not block
            # other inserts of links into the space, and `of` leaves the joined folder row unlocked.
            # Taking the space row first breaks no lock order, because this write locks no file row.
            SignalSpace.live(space.team_id).select_for_update(no_key=True, of=("self",)).get(pk=space.pk)
            known = set(
                SignalReport.objects.filter(team_id=report_team_id, id__in=report_ids)
                .exclude(status=SignalReport.Status.DELETED)
                .values_list("id", flat=True)
            )
            missing = sorted(str(report_id) for report_id in set(report_ids) - known)
            if missing:
                raise serializers.ValidationError(
                    {"report_ids": f"No report with the ID {', '.join(missing)} in this project."}
                )
            SignalSpaceReport.all_teams.bulk_create(
                [
                    SignalSpaceReport(
                        team_id=space.team_id, space=space, report_id=report_id, source=source, added_by=added_by
                    )
                    for report_id in known
                ],
                # A repeated request, or a report that another writer added first, changes nothing.
                ignore_conflicts=True,
            )
    except IntegrityError:
        # Postgres checks the deferred foreign keys when the outermost transaction commits, so a
        # report deleted after the check fails here when this block is the outermost.
        raise serializers.ValidationError({"report_ids": "A report was deleted. Read the reports again."})


def remove_report(space: SignalSpace, report_id: UUID, *, report_team_id: int | None = None) -> None:
    """Take a report out of the space. The report itself stays. Raises `SignalSpaceReport.DoesNotExist`.

    With `report_team_id`, only a report of that team counts, because a space spans the project's
    environments and a caller acts on its own environment's reports.
    """
    links = SignalSpaceReport.all_teams.filter(space_id=space.pk, report_id=report_id)
    if report_team_id is not None:
        links = links.filter(report__team_id=report_team_id)
    deleted, _ = links.delete()
    if not deleted:
        raise SignalSpaceReport.DoesNotExist()


def in_space(space_id: UUID) -> Q:
    """A filter on `SignalReport` that keeps the reports in this space, when the space is live."""
    return Q(
        Exists(
            SignalSpaceReport.all_teams.filter(
                SignalSpace.live_q("space__"), space_id=space_id, report_id=OuterRef("id")
            )
        )
    )


def space_ids_by_report(report_ids: Collection[UUID | str]) -> dict[str, list[UUID]]:
    """The spaces that hold each of these reports, by report ID, in one query. Reports in no space are left out."""
    by_report: dict[str, list[UUID]] = {}
    if not report_ids:
        return by_report
    links = (
        SignalSpaceReport.all_teams.filter(SignalSpace.live_q("space__"), report_id__in=report_ids)
        .order_by("created_at", "id")
        .values_list("report_id", "space_id")
    )
    for report_id, space_id in links:
        by_report.setdefault(str(report_id), []).append(space_id)
    return by_report
