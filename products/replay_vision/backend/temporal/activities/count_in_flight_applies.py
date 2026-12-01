from django.utils import timezone

from products.replay_vision.backend.capacity import count_in_flight, count_in_flight_rows, in_flight_headroom
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.temporal.constants import COUNT_IN_FLIGHT_APPLIES_TIMEOUT
from products.replay_vision.backend.temporal.metrics import record_sweep_outcome
from products.replay_vision.backend.temporal.query_budget import bounded_queries
from products.replay_vision.backend.temporal.sweep_types import CountInFlightAppliesInputs, InFlightApplyCounts


def count_in_flight_applies(inputs: CountInFlightAppliesInputs) -> InFlightApplyCounts:
    # Its own budget, because the folded sweep tick runs the budget check first in the same attempt.
    with bounded_queries(COUNT_IN_FLIGHT_APPLIES_TIMEOUT, from_attempt_start=False):
        rows = count_in_flight_rows(inputs.team_id, inputs.scanner_id)
    in_flight = count_in_flight(inputs.team_id, inputs.scanner_id, rows=rows)
    # The workflow makes the same call on these counts; recorded here because metrics
    # can't be emitted from deterministic workflow code.
    if in_flight_headroom(in_flight, scheduled=True) <= 0:
        record_sweep_outcome("throttled")
        if in_flight.scanner > 0:
            # A scanner that fills its in-flight cap skips the candidate query, which would otherwise read as
            # finding nothing and slow its schedule while it is busiest.
            ReplayScanner.objects.filter(pk=inputs.scanner_id).update(last_found_candidates_at=timezone.now())
    return InFlightApplyCounts(scanner=in_flight.scanner, team=in_flight.team)
