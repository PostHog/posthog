from uuid import UUID

from django.utils import timezone

from products.replay_vision.backend.capacity import InFlight, count_in_flight, count_in_flight_rows, in_flight_headroom
from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.temporal.constants import COUNT_IN_FLIGHT_APPLIES_TIMEOUT
from products.replay_vision.backend.temporal.metrics import record_sweep_outcome
from products.replay_vision.backend.temporal.query_budget import bounded_queries


def count_in_flight_applies(team_id: int, scanner_id: UUID) -> InFlight:
    """What a sweep tick counts against the caps, recording the throttled outcome when nothing fits."""
    # Its own budget, because the folded sweep tick runs the budget check first in the same attempt.
    with bounded_queries(COUNT_IN_FLIGHT_APPLIES_TIMEOUT, from_attempt_start=False):
        rows = count_in_flight_rows(team_id, scanner_id)
    in_flight = count_in_flight(team_id, scanner_id, rows=rows)
    if in_flight_headroom(in_flight, scheduled=True) <= 0:
        record_sweep_outcome("throttled")
        if in_flight.scanner > 0:
            # A scanner that fills its in-flight cap skips the candidate query, which would otherwise read as
            # finding nothing and slow its schedule while it is busiest.
            ReplayScannerSweepState.objects.unscoped().filter(pk=scanner_id).update(
                last_found_candidates_at=timezone.now()
            )
    return in_flight
