from temporalio import activity

from products.replay_vision.backend.capacity import InFlight, count_in_flight_rows, in_flight_headroom
from products.replay_vision.backend.core.constants import build_apply_scanner_workflow_id
from products.replay_vision.backend.enqueue_claims import claim_enqueue_slot_prefix
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.temporal.activities.advance_scanner_watermark import advance_scanner_watermark
from products.replay_vision.backend.temporal.activities.check_scanner_budget import check_scanner_budget
from products.replay_vision.backend.temporal.activities.count_in_flight_applies import count_in_flight_applies
from products.replay_vision.backend.temporal.activities.find_scanner_candidates import find_scanner_candidates
from products.replay_vision.backend.temporal.constants import COUNT_IN_FLIGHT_APPLIES_TIMEOUT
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
    headroom = in_flight_headroom(InFlight(team=in_flight.team, scanner=in_flight.scanner), scheduled=True)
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
    # Counted again because the candidate query can outlast the claim release grace, which makes the earlier count under-count.
    try:
        with bounded_queries(COUNT_IN_FLIGHT_APPLIES_TIMEOUT, from_attempt_start=False):
            rows = count_in_flight_rows(inputs.team_id, inputs.scanner_id)
    except Exception:
        # Admits nothing rather than failing the tick, because a retry would find priming already marked done.
        record_sweep_outcome("in_flight_count_failed")
        activity.logger.warning(
            "replay_vision.in_flight_count_failed", extra={"scanner_id": str(inputs.scanner_id)}, exc_info=True
        )
        admitted = 0
    else:
        admitted = claim_enqueue_slot_prefix(
            team_id=inputs.team_id,
            scanner_id=inputs.scanner_id,
            workflow_ids=[build_apply_scanner_workflow_id(inputs.scanner_id, c.session_id) for c in ordered],
            team_in_flight_rows=rows.team,
            scanner_in_flight_rows=rows.scanner,
            scheduled=True,
        )
    fast = found.candidates[:admitted]
    deep = found.deep_candidates[: admitted - len(fast)]
    priming = found.priming_candidates[: admitted - len(fast) - len(deep)]
    if found.priming_candidates and not priming:
        # The candidate query marked priming done, so re-arm it when the claim refused every priming candidate.
        ReplayScanner.objects.filter(pk=inputs.scanner_id).update(primed_at=None)
    if admitted == 0:
        return None

    update: dict[str, object] = {"candidates": fast, "deep_candidates": deep, "priming_candidates": priming}
    if len(fast) < len(found.candidates):
        update["keyset_end"], update["keyset_session_id"] = fast[-1].session_end, fast[-1].session_id
    if len(deep) < len(found.deep_candidates):
        # The deep pass walks oldest first, so its last admitted candidate is a sound resume point.
        update["deep_swept_through"] = deep[-1].session_end if deep else None
        update["deep_keyset_session_id"] = deep[-1].session_id if deep else ""
    return found.model_copy(update=update)
