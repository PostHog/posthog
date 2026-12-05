"""Which reports are in which spaces."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

from django.db import connection, transaction
from django.db.models import Exists, Model, OuterRef, Q

from rest_framework import serializers

from posthog.models import User

from products.signals.backend.models import SignalReport, SignalScoutRun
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
    with transaction.atomic():
        # Locks out a delete of the space until the links commit. NO KEY UPDATE does not block
        # other inserts of links into the space, and `of` leaves the joined folder row unlocked.
        # Taking the space row first breaks no lock order, because this write locks no file row.
        SignalSpace.live(space.team_id).select_for_update(no_key=True, of=("self",)).get(pk=space.pk)
        found = (
            SignalReport.objects.filter(team_id=report_team_id, id__in=report_ids)
            .exclude(status=SignalReport.Status.DELETED)
            .values_list("id", flat=True)
        )
        # The foreign key check at commit takes this lock anyway. Taken before the insert, it waits for a merge
        # that holds a report FOR UPDATE before this write inserts a link that the merge may be inserting too, so
        # the two cannot wait on each other. It also keeps a report from being deleted between this check and commit.
        known = lock_key_share(SignalReport, list(found))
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
                for report_id in sorted(known)
            ],
            # A repeated request, or a report that another writer added first, changes nothing.
            ignore_conflicts=True,
        )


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


def file_scout_report(run: SignalScoutRun, report_id: UUID) -> None:
    """Put a report that the run just created in the space stamped on the run at dispatch.

    The scout must still be in that live space. A run with no stamp, or whose scout moved to another
    space or left it since dispatch, files nothing, because the space endpoints refuse that run too.
    Runs inside the transaction that creates the report, so the report always exists here.
    """
    stamped = (run.metadata or {}).get("space_id")
    if run.scout_config_id is None or not stamped:
        return
    space = SignalSpace.live(run.team_id).filter(scouts__id=run.scout_config_id).first()
    if space is None or str(space.id) != stamped:
        return
    # Key share, as a merge takes it, and not the NO KEY UPDATE of a person's add. This transaction can
    # hold the team's report-link advisory lock already. A person's add can hold the space NO KEY UPDATE
    # while it waits for a report that a merge holds, and the merge can wait for that advisory lock, so
    # a wait for NO KEY UPDATE here would close the cycle. The report is new in this transaction, so no
    # other writer holds it.
    # SKIP LOCKED, because this transaction holds the run row: a space delete holds the space row and waits
    # for the scout config row, which `reserve_scout_report_action` holds while it waits for the run row.
    # Only a delete takes a lock on the space row that conflicts with key share, so a skipped row is a space
    # being deleted, and the report stays out of it even when that delete rolls back.
    if not lock_key_share(SignalSpace, [space.id], skip_locked=True):
        return
    # Decided again under the lock, because the space can be deleted or leave the top level, and the scout
    # can leave it, after the read above. The lock stops a delete of the space until commit. A detach or a move
    # of the collection that commits after this query is not stopped.
    if not SignalSpace.live(run.team_id).filter(pk=space.id, scouts__id=run.scout_config_id).exists():
        return
    SignalSpaceReport.all_teams.bulk_create(
        [
            SignalSpaceReport(
                team_id=space.team_id, space_id=space.id, report_id=report_id, source=SignalSpaceReport.Source.SCOUT
            )
        ],
        ignore_conflicts=True,
    )


def inherit_report_spaces(report: SignalReport, *, from_report_ids: Collection[UUID]) -> None:
    """Put the report in each live space that holds one of `from_report_ids`. A space it is already in stays as it is.

    The merge and the recurrence fork call this while they hold report rows FOR UPDATE.
    """
    team_by_space = dict(
        SignalSpace.live(report.team_id)
        .filter(report_links__report_id__in=from_report_ids)
        .values_list("id", "team_id")
        .distinct()
    )
    # Key share, not the NO KEY UPDATE that `add_reports` takes: a writer can hold a space row NO KEY UPDATE while
    # it waits for one of the caller's report rows, and key share does not wait behind it. It still waits for a
    # space delete, and a space deleted after the read above does not come back, so it gets no link.
    locked = lock_key_share(SignalSpace, team_by_space)
    SignalSpaceReport.all_teams.bulk_create(
        [
            SignalSpaceReport(
                team_id=team_by_space[space_id], space_id=space_id, report=report, source=SignalSpaceReport.Source.MERGE
            )
            for space_id in sorted(locked)
        ],
        ignore_conflicts=True,
    )


def lock_key_share(model: type[Model], ids: Collection[UUID], *, skip_locked: bool = False) -> set[UUID]:
    """Lock these rows FOR KEY SHARE, in ID order, and return the IDs of the ones that exist.

    Key share keeps a row from being deleted until the transaction ends, and conflicts with nothing weaker
    than FOR UPDATE. Django's `select_for_update` has no mode for it. With `skip_locked`, a row that another
    transaction holds in a conflicting mode is left out of the result instead of waited for.
    """
    if not ids:
        return set()
    # The identifiers come from the model's metadata, not from input, and the IDs go in as a parameter.
    table = connection.ops.quote_name(model._meta.db_table)
    query = f"SELECT id FROM {table} WHERE id = ANY(%s) ORDER BY id FOR KEY SHARE"
    if skip_locked:
        query += " SKIP LOCKED"
    with connection.cursor() as cursor:
        cursor.execute(query, [sorted(ids)])
        return {row[0] for row in cursor.fetchall()}
