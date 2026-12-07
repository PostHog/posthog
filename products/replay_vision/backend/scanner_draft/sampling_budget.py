"""Fitting a draft's sampling rate to the spend the person allows."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import structlog

from posthog.schema import RecordingsQuery

from posthog.models.team import Team
from posthog.models.user import User

from products.replay_vision.backend.models.replay_scanner import apply_experiment_targeting
from products.replay_vision.backend.queries.scanner_candidate_query import MIN_SAMPLING_RATE, SAMPLE_RATE_PRECISION
from products.replay_vision.backend.queries.scanner_volume_estimate import (
    PREVIEW_ESTIMATE_BUDGET,
    estimate_scanner_session_volume,
    project_monthly_observations,
)
from products.replay_vision.backend.scanner_query import NarrowingRefusal, narrow_chosen_query

from . import draft_result

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, kw_only=True)
class _BudgetSolution:
    sampling_rate: float
    estimated_monthly_observations: int


def _floor_to_precision(rate: float) -> float:
    """Round the rate DOWN to the model's precision: rounding up would overspend the stated budget."""
    return max(MIN_SAMPLING_RATE, int(rate * SAMPLE_RATE_PRECISION) / SAMPLE_RATE_PRECISION)


def _solve_budget(
    *,
    team: Team,
    user: User,
    query: dict[str, Any] | None,
    monthly_credit_budget: int,
    credits_per_observation: int,
    experiment_targeting: dict[str, Any] | None = None,
) -> _BudgetSolution:
    """Solve the random sampling rate from the stated credit budget.

    The budget is credits, so the number of recordings it buys depends on the chosen model's price:
    a pricier model buys fewer recordings. Convert to an observation budget first, then solve.

    Budget covers everything: watch everything. Budget below the matched volume: solve the random
    rate so the projection lands on the budget.

    Raises on estimate failure; the caller degrades to an uncosted draft.
    """
    monthly_scan_budget = monthly_credit_budget // max(1, credits_per_observation)
    # Targeting is merged in here, never into the draft's own `query`: the estimate has to count the
    # experiment's participants rather than every session the pages match, or the budget is solved
    # against a population many times larger than the scan's, while the query the wizard saves stays
    # the exposure-free blob the API accepts.
    recordings_query = apply_experiment_targeting(
        RecordingsQuery.model_validate(query or {"kind": "RecordingsQuery"}), experiment_targeting
    )
    estimate = estimate_scanner_session_volume(
        team=team,
        query=recordings_query,
        user=user,
        budget=PREVIEW_ESTIMATE_BUDGET,
    )
    monthly_all = project_monthly_observations(estimate, 1.0)
    rate = 1.0 if monthly_all <= monthly_scan_budget else _floor_to_precision(monthly_scan_budget / monthly_all)
    return _BudgetSolution(sampling_rate=rate, estimated_monthly_observations=round(monthly_all * rate))


# The model's rationale describes the narrower filter, so a dropped proposal needs a note or it misleads.
_NARROWING_REFUSAL_NOTES: dict[NarrowingRefusal, str] = {
    NarrowingRefusal.OR_OPERAND: (
        "Your filter matches recordings that meet any one of its conditions, so nothing could be added to it. "
        "This watches the recordings you picked."
    ),
    NarrowingRefusal.INVALID: (
        "The filters suggested for yours would make a filter a scanner can't save. This watches the "
        "recordings you picked."
    ),
    NarrowingRefusal.MATCHED_NOTHING: (
        "The filters suggested for yours matched no recent recordings. This watches the recordings you picked."
    ),
    NarrowingRefusal.UNVERIFIED: (
        "The filters suggested for yours could not be checked against recent recordings. This watches the "
        "recordings you picked."
    ),
}


def _settle_chosen_scope(
    draft: draft_result.ScannerDraft,
    *,
    chosen: dict[str, Any],
    solve: Callable[[dict[str, Any] | None], _BudgetSolution],
    has_match: Callable[[dict[str, Any]], bool],
    team_id: int,
) -> draft_result.ScannerDraft:
    """The draft on the user's chosen filter, narrowed by the model's filters only where that is shown to work.

    The chosen filter is the user's, so it is kept whatever it matches. The model's filters are a
    proposal: they are kept only when the combined filter is one a scanner can save, and the
    recordings list finds a recent recording that matches it. That check applies negative filters,
    which the estimate skips, so it is the check, and the estimate only prices the filter that won.
    Every other outcome keeps the chosen filter, and the rationale says why whenever a proposal was
    dropped.
    """
    narrowing = narrow_chosen_query(chosen, draft.query)
    refusal = narrowing.refusal
    query, additions = chosen, None
    if narrowing.additions is not None:
        try:
            matched: bool | None = has_match(narrowing.query)
        except Exception:
            logger.warning("replay_vision.scanner_draft.narrowing_check_failed", team_id=team_id, exc_info=True)
            matched = None
        if matched:
            query, additions = narrowing.query, narrowing.additions
        else:
            refusal = NarrowingRefusal.MATCHED_NOTHING if matched is False else NarrowingRefusal.UNVERIFIED
    draft = replace(draft, query=query, query_additions=additions, narrowing_refusal=refusal.value if refusal else None)
    if refusal is not None:
        draft = replace(draft, rationale=_rationale_with_note(draft.rationale, _NARROWING_REFUSAL_NOTES[refusal]))
    return _costed(draft, _solve_or_none(solve, query, team_id=team_id))


def _solve_or_none(
    solve: Callable[[dict[str, Any] | None], _BudgetSolution], query: dict[str, Any] | None, *, team_id: int
) -> _BudgetSolution | None:
    """The budget solution for `query`, or None when counting failed."""
    try:
        return solve(query)
    except Exception:
        # A slow count must not throw away a good draft; the wizard falls back to its defaults.
        logger.warning("replay_vision.scanner_draft.budget_solve_failed", team_id=team_id, exc_info=True)
        return None


def _costed(draft: draft_result.ScannerDraft, solution: _BudgetSolution | None) -> draft_result.ScannerDraft:
    """The draft with its sampling rate solved, or left empty for the wizard's defaults when counting failed."""
    if solution is None:
        return replace(draft, sampling_rate=None, estimated_monthly_observations=None)
    return replace(
        draft,
        sampling_rate=solution.sampling_rate,
        estimated_monthly_observations=solution.estimated_monthly_observations,
    )


def _fall_back_to_pages(
    *,
    team: Team,
    draft: draft_result.ScannerDraft,
    solution: _BudgetSolution,
    fallback: dict[str, Any],
    relaxed: _BudgetSolution,
) -> tuple[draft_result.ScannerDraft, _BudgetSolution]:
    """Replace a filter that matches no sessions with the draft's page filter.

    Events and actions AND with everything else, so one that the product stopped emitting takes the
    whole filter to zero and the scanner never runs. The pages come from measured traffic, which
    makes them the one part of the filter that cannot be dead.

    Returns the draft and solution unchanged when the pages match nothing either, because widening
    to every session would scan a product the goal never asked about.
    """
    if relaxed.estimated_monthly_observations == 0:
        return draft, solution

    dropped_events = len(draft.query.get("events") or []) if draft.query else 0
    dropped_actions = len(draft.query.get("actions") or []) if draft.query else 0
    logger.warning(
        "replay_vision.scanner_draft.filters_matched_nothing",
        team_id=team.id,
        dropped_events=dropped_events,
        dropped_actions=dropped_actions,
    )
    rationale = _fallback_rationale(draft.rationale, dropped_events=dropped_events, dropped_actions=dropped_actions)
    return replace(draft, query=fallback, rationale=rationale), relaxed


def _fallback_rationale(rationale: str, *, dropped_events: int, dropped_actions: int) -> str:
    """The draft's rationale plus a note that the filter it describes was replaced.

    The rationale still describes the filter the model picked, so leaving it alone would tell the
    user this scanner watches something it no longer watches.
    """
    if dropped_events and dropped_actions:
        filters = "event and action filters"
    else:
        filters = "event filter" if dropped_events else "action filter"
    return _rationale_with_note(
        rationale, f"The {filters} matched no recent recordings, so this scans the pages instead."
    )


def _rationale_with_note(rationale: str, note: str) -> str:
    """Trims the model's own text rather than the note, so the note cannot be cut in half by the cap."""
    return f"{rationale[: draft_result._MAX_RATIONALE_LENGTH - len(note) - 1].strip()} {note}".strip()
