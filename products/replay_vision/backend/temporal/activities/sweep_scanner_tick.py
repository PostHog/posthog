from temporalio import activity

from products.replay_vision.backend.enqueue_claims import claim_enqueue_slot_prefix
from products.replay_vision.backend.temporal.activities.advance_scanner_watermark import advance_scanner_watermark
from products.replay_vision.backend.temporal.activities.check_scanner_budget import check_scanner_budget
from products.replay_vision.backend.temporal.activities.count_in_flight_applies import (
    count_in_flight_applies,
    count_in_flight_rows,
)
from products.replay_vision.backend.temporal.activities.find_scanner_candidates import find_scanner_candidates
from products.replay_vision.backend.temporal.constants import (
    COUNT_IN_FLIGHT_APPLIES_TIMEOUT,
    build_apply_scanner_workflow_id,
    in_flight_headroom,
)
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.metrics import record_sweep_outcome
from products.replay_vision.backend.temporal.query_budget import bounded_queries
from products.replay_vision.backend.temporal.sweep_types import (
    CheckScannerBudgetInputs,
    CountInFlightAppliesInputs,
    FindScannerCandidatesInputs,
    FindScannerCandidatesOutput,
    SweepScannerInputs,
    SweepScannerTickOutput,
    watermark_advance,
)


@activity.defn
@track_activity()
def sweep_scanner_tick_activity(inputs: SweepScannerInputs) -> SweepScannerTickOutput:
    """Temporal bills each scheduled activity, and most ticks find nothing, so an empty tick ends here.

    A tick with candidates leaves the watermark to the workflow, which must start the children first.
    """
    try:
        budget = check_scanner_budget(CheckScannerBudgetInputs(scanner_id=inputs.scanner_id, team_id=inputs.team_id))
        if budget.capped:
            return SweepScannerTickOutput()
    except Exception:
        # Fails open because admissions stay gated at the persistence boundary.
        record_sweep_outcome("scanner_budget_check_failed")
        activity.logger.warning(
            "replay_vision.scanner_budget_check_failed", extra={"scanner_id": str(inputs.scanner_id)}, exc_info=True
        )

    try:
        in_flight = count_in_flight_applies(
            CountInFlightAppliesInputs(scanner_id=inputs.scanner_id, team_id=inputs.team_id)
        )
    except Exception:
        # Ends the tick rather than retrying it or dispatching against an unknown load; the next tick counts again.
        record_sweep_outcome("in_flight_count_failed")
        activity.logger.warning(
            "replay_vision.in_flight_count_failed", extra={"scanner_id": str(inputs.scanner_id)}, exc_info=True
        )
        return SweepScannerTickOutput()
    headroom = in_flight_headroom(in_flight.scanner, in_flight.team)
    if headroom <= 0:
        # At a cap, so drain before fetching more. The watermark holds and the next tick resumes from it.
        activity.logger.info(
            "replay_vision.sweep_throttled",
            extra={
                "scanner_id": str(inputs.scanner_id),
                "scanner_in_flight": in_flight.scanner,
                "team_in_flight": in_flight.team,
            },
        )
        return SweepScannerTickOutput()

    found = find_scanner_candidates(
        FindScannerCandidatesInputs(scanner_id=inputs.scanner_id, team_id=inputs.team_id, candidate_limit=headroom)
    )
    if found.candidates or found.deep_candidates or found.priming_candidates:
        admitted = _claim_dispatch_slots(inputs, found)
        if admitted is None:
            # Every slot went to a racing dispatcher, so the watermark holds and the next tick finds the batch again.
            record_sweep_outcome("sweep_claims_refused")
            return SweepScannerTickOutput()
        return SweepScannerTickOutput(dispatch=admitted)

    advance = watermark_advance(inputs.scanner_id, found)
    if advance is not None:
        advance_scanner_watermark(advance)
    return SweepScannerTickOutput()


def _claim_dispatch_slots(
    inputs: SweepScannerInputs, found: FindScannerCandidatesOutput
) -> FindScannerCandidatesOutput | None:
    """Claim slots so racing dispatchers see children not yet persisted, keeping the admitted prefix and stopping each watermark at it."""
    ordered = [*found.candidates, *found.deep_candidates, *found.priming_candidates]
    with bounded_queries(COUNT_IN_FLIGHT_APPLIES_TIMEOUT, from_attempt_start=False):
        rows = count_in_flight_rows(inputs.team_id, inputs.scanner_id)
    admitted = claim_enqueue_slot_prefix(
        team_id=inputs.team_id,
        scanner_id=inputs.scanner_id,
        workflow_ids=[build_apply_scanner_workflow_id(inputs.scanner_id, c.session_id) for c in ordered],
        team_in_flight_rows=rows["team"],
        scanner_in_flight_rows=rows["scanner"],
        scheduled=True,
    )
    if admitted == len(ordered):
        return found
    if admitted == 0:
        return None

    fast = len(found.candidates)
    if admitted < fast:
        last = found.candidates[admitted - 1]
        return found.model_copy(
            update={
                "candidates": found.candidates[:admitted],
                "keyset_end": last.session_end,
                "keyset_session_id": last.session_id,
                "deep_candidates": [],
                "deep_swept_through": None,
                "deep_keyset_session_id": "",
                "priming_candidates": [],
            }
        )
    deep_admitted = admitted - fast
    if deep_admitted < len(found.deep_candidates):
        # The deep pass walks oldest first, so its last admitted candidate is a sound resume point.
        last_deep = found.deep_candidates[deep_admitted - 1] if deep_admitted else None
        return found.model_copy(
            update={
                "deep_candidates": found.deep_candidates[:deep_admitted],
                "deep_swept_through": last_deep.session_end if last_deep else None,
                "deep_keyset_session_id": last_deep.session_id if last_deep else "",
                "priming_candidates": [],
            }
        )
    return found.model_copy(
        update={"priming_candidates": found.priming_candidates[: admitted - fast - len(found.deep_candidates)]}
    )
