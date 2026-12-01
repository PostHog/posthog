"""In-flight scan capacity: what a team, scanner or backfill has running, and how many more scans fit."""

from uuid import UUID

from django.db.models import Count, Q

from posthog.dataclasses import frozen

from products.replay_vision.backend.core.constants import (
    MAX_IN_FLIGHT_APPLIES_PER_BACKFILL,
    scanner_in_flight_cap,
    team_in_flight_cap,
)
from products.replay_vision.backend.enqueue_claims import pending_enqueue_claims
from products.replay_vision.backend.models.replay_observation import ReplayObservation


@frozen
class InFlight:
    """In-flight scans per cap; `scanner` and `backfill` stay zero when the count was not asked for one."""

    team: int
    scanner: int = 0
    backfill: int = 0


def count_in_flight_rows(team_id: int, scanner_id: UUID | None = None, backfill_id: UUID | None = None) -> InFlight:
    """Persisted pending and running rows, which is the form the claim protocol wants because it adds claims itself.

    Rows rather than Temporal visibility, so concurrency shares the quota system's single notion of in-flight.
    """
    aggregates = {"team": Count("id")}
    if scanner_id is not None:
        aggregates["scanner"] = Count("id", filter=Q(scanner_id=scanner_id))
    if backfill_id is not None:
        aggregates["backfill"] = Count("id", filter=Q(backfill_id=backfill_id))
    return InFlight(**ReplayObservation.in_flight_for_team(team_id).aggregate(**aggregates))


def count_in_flight(
    team_id: int, scanner_id: UUID | None = None, backfill_id: UUID | None = None, rows: InFlight | None = None
) -> InFlight:
    """Capacity as the caps see it: persisted rows plus slots claimed but not yet persisted.

    Pass `rows` when the caller already has the raw counts, so the aggregate runs once rather than twice.
    """
    if rows is None:
        rows = count_in_flight_rows(team_id, scanner_id, backfill_id)
    # The backfill claims matter as much as the others: without them the sub-cap only ever sees persisted
    # rows, so the next tick re-spends the slots this one took while its children were still queued.
    claims = pending_enqueue_claims(team_id, scanner_id, backfill_id)
    return InFlight(
        team=rows.team + claims["team"],
        scanner=rows.scanner + claims.get("scanner", 0),
        backfill=rows.backfill + claims.get("backfill", 0),
    )


def in_flight_headroom(in_flight: InFlight, *, scheduled: bool) -> int:
    """How many more scans fit under the tighter of the team and scanner caps, negative once over.

    Scheduled dispatch (a sweep or backfill tick) stops short of the caps by the on-demand reserve.
    """
    return min(
        scanner_in_flight_cap(scheduled=scheduled) - in_flight.scanner,
        team_in_flight_cap(scheduled=scheduled) - in_flight.team,
    )


def backfill_dispatch_budget(in_flight: InFlight) -> int:
    """How many apply-scanner children one backfill tick may dispatch: the scheduled headroom, bounded by the backfill sub-cap."""
    return min(
        in_flight_headroom(in_flight, scheduled=True),
        MAX_IN_FLIGHT_APPLIES_PER_BACKFILL - in_flight.backfill,
    )
