"""A pipeline's research mode: what its next scheduled research run is.

The training agent's verdict is advice from an untrusted author. Completion applies it to the
pipeline only when the backend's own evidence (``evidence.py``) supports it, and only for a run the
sweep started. A mode a person set is never changed by a verdict or by the backend.

The kickoff moves a pipeline back to ``search`` on conditions the backend checks itself
(``return_to_search_reason()``), so no mode outlives the reason it was set for.
"""

from datetime import datetime

import structlog

from posthog.dataclasses import frozen

from products.autoresearch.backend.models import (
    AutoresearchModel,
    AutoresearchPipeline,
    AutoresearchSuggestion,
    AutoresearchTrainingRun,
)
from products.autoresearch.backend.training.evidence import ResearchEvidence, validated_dates

logger = structlog.get_logger(__name__)

Mode = AutoresearchPipeline.ResearchMode
Source = AutoresearchPipeline.ResearchModeSource
Verdict = AutoresearchTrainingRun.Verdict
KickoffReason = AutoresearchTrainingRun.KickoffReason

# Completed research runs since the last gain that a refresh_only verdict needs, this run included.
REFRESH_MIN_RUNS_SINCE_GAIN = 3
# Validated prediction dates of the champion that end waiting_for_outcomes.
OUTCOMES_MIN_VALIDATED_DATES = 3
# Days in refresh with no search run before the backend searches again.
REFRESH_MAX_DAYS_WITHOUT_SEARCH = 90
# Days in needs_attention before the backend searches again, when no person has changed the mode.
NEEDS_ATTENTION_MAX_DAYS = 30

_VERDICT_MODES: dict[str, str] = {
    Verdict.CONTINUE: Mode.SEARCH,
    Verdict.REFRESH_ONLY: Mode.REFRESH,
    Verdict.WAIT_FOR_OUTCOMES: Mode.WAITING_FOR_OUTCOMES,
    Verdict.NEEDS_ATTENTION: Mode.NEEDS_ATTENTION,
}

# The runs the sweep starts. A manual run and an external agent's run (also manual) give advice only.
_SWEEP_KICKOFF_REASONS = frozenset(
    {KickoffReason.EXPLORE, KickoffReason.SCHEDULED, KickoffReason.RESCUE, KickoffReason.REFRESH}
)

# The runs that search with the pipeline's full iteration budget.
_SEARCH_KICKOFF_REASONS = (KickoffReason.EXPLORE, KickoffReason.SCHEDULED, KickoffReason.MANUAL)


@frozen
class VerdictDecision:
    # Whether the backend accepted the verdict. An accepted verdict can leave the mode as it is.
    applied: bool
    # The mode to store, or None when the pipeline keeps its mode.
    mode: str | None
    # Why the verdict was not applied: "advice_only", "person_hold" or "not_supported". None when applied.
    not_applied_reason: str | None = None


def decide_verdict(
    *,
    verdict: str,
    kickoff_reason: str | None,
    evidence: ResearchEvidence | None,
    current_mode: str,
    current_source: str | None,
) -> VerdictDecision:
    """What a run's verdict does to its pipeline's research mode."""
    if kickoff_reason not in _SWEEP_KICKOFF_REASONS:
        return VerdictDecision(applied=False, mode=None, not_applied_reason="advice_only")
    # A person's search is no hold: setting search is how a person hands the mode back.
    if current_source == Source.PERSON and current_mode != Mode.SEARCH:
        return VerdictDecision(applied=False, mode=None, not_applied_reason="person_hold")
    if verdict == Verdict.REFRESH_ONLY and (
        evidence is None or evidence.research_runs_since_gain < REFRESH_MIN_RUNS_SINCE_GAIN
    ):
        return VerdictDecision(applied=False, mode=None, not_applied_reason="not_supported")
    # first_outcome_due is set only for a champion with no validated date.
    if verdict == Verdict.WAIT_FOR_OUTCOMES and (evidence is None or evidence.first_outcome_due is None):
        return VerdictDecision(applied=False, mode=None, not_applied_reason="not_supported")
    mode = _VERDICT_MODES[verdict]
    return VerdictDecision(applied=True, mode=mode if mode != current_mode else None)


def apply_verdict(
    training_run: AutoresearchTrainingRun,
    *,
    pipeline: AutoresearchPipeline,
    evidence: ResearchEvidence | None,
    now: datetime,
) -> bool | None:
    """Apply the run's verdict to the pipeline, which the caller holds under its row lock.

    Returns whether the verdict was applied, or None when the run has no verdict.
    """
    if training_run.verdict is None:
        return None
    decision = decide_verdict(
        verdict=training_run.verdict,
        kickoff_reason=training_run.kickoff_reason,
        evidence=evidence,
        current_mode=pipeline.research_mode,
        current_source=pipeline.research_mode_source,
    )
    if decision.not_applied_reason == "not_supported":
        logger.info(
            "autoresearch_verdict_not_applied",
            training_run_id=str(training_run.pk),
            pipeline_id=str(pipeline.pk),
            verdict=training_run.verdict,
            evidence=evidence.to_summary() if evidence is not None else None,
        )
    if decision.mode is not None:
        _set_mode(
            pipeline,
            mode=decision.mode,
            source=Source.AGENT,
            reason=training_run.verdict_reason or None,
            now=now,
        )
    return decision.applied


def return_to_search_reason(
    *,
    mode: str,
    source: str | None,
    changed_at: datetime | None,
    has_champion: bool,
    champion_refittable: bool,
    champion_validated_dates: int,
    user_suggestion_queued: bool,
    last_search_at: datetime | None,
    now: datetime,
) -> str | None:
    """Why the backend moves the pipeline back to search now, or None when it keeps its mode."""
    if mode == Mode.SEARCH or source == Source.PERSON:
        return None
    if mode == Mode.WAITING_FOR_OUTCOMES:
        if not has_champion:
            return "The pipeline has no champion to wait for outcomes on."
        if champion_validated_dates >= OUTCOMES_MIN_VALIDATED_DATES:
            return f"The champion has realized results on {champion_validated_dates} prediction dates."
        return None
    if mode == Mode.REFRESH:
        if not champion_refittable:
            return "The pipeline has no champion that a refresh run can refit unchanged."
        if user_suggestion_queued:
            return "A person queued a suggestion for the next research run."
        since = max((moment for moment in (last_search_at, changed_at) if moment is not None), default=None)
        if since is None or (now - since).days >= REFRESH_MAX_DAYS_WITHOUT_SEARCH:
            return f"No research run has searched for a better model in {REFRESH_MAX_DAYS_WITHOUT_SEARCH} days."
        return None
    if mode == Mode.NEEDS_ATTENTION:
        if changed_at is None or (now - changed_at).days >= NEEDS_ATTENTION_MAX_DAYS:
            return f"No one changed the research mode in {NEEDS_ATTENTION_MAX_DAYS} days."
        return None
    return None


def pending_return_to_search(
    pipeline: AutoresearchPipeline,
    *,
    champion: AutoresearchModel | None,
    champion_refittable: bool,
    now: datetime,
) -> str | None:
    """Why the next kickoff moves the pipeline back to search, or None. Reads only, so the kickoff
    can rank the team's other pipelines by the mode their own kickoff would follow."""
    mode = pipeline.research_mode
    if mode == Mode.SEARCH or pipeline.research_mode_source == Source.PERSON:
        return None
    runs = AutoresearchTrainingRun.objects.filter(pipeline=pipeline)
    reason = return_to_search_reason(
        mode=mode,
        source=pipeline.research_mode_source,
        changed_at=pipeline.research_mode_changed_at,
        has_champion=champion is not None,
        champion_refittable=champion_refittable,
        champion_validated_dates=(
            validated_dates(champion) if mode == Mode.WAITING_FOR_OUTCOMES and champion is not None else 0
        ),
        user_suggestion_queued=(
            mode == Mode.REFRESH
            and AutoresearchSuggestion.objects.filter(
                pipeline=pipeline,
                source=AutoresearchSuggestion.Source.USER,
                status=AutoresearchSuggestion.Status.QUEUED,
            ).exists()
        ),
        last_search_at=(
            runs.filter(kickoff_reason__in=_SEARCH_KICKOFF_REASONS)
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
            if mode == Mode.REFRESH
            else None
        ),
        now=now,
    )
    return reason


def return_to_search_if_due(
    pipeline: AutoresearchPipeline,
    *,
    champion: AutoresearchModel | None,
    champion_refittable: bool,
    now: datetime,
) -> bool:
    """Move the pipeline, which the caller holds under its row lock, back to search when a condition holds."""
    reason = pending_return_to_search(pipeline, champion=champion, champion_refittable=champion_refittable, now=now)
    if reason is None:
        return False
    logger.info(
        "autoresearch_research_mode_returned_to_search",
        pipeline_id=str(pipeline.pk),
        previous_mode=pipeline.research_mode,
        reason=reason,
    )
    _set_mode(pipeline, mode=Mode.SEARCH, source=Source.BACKEND, reason=reason, now=now)
    return True


def set_mode_by_person(pipeline: AutoresearchPipeline, *, mode: str, now: datetime) -> None:
    """Record a person's choice on the pipeline, which the caller saves. Search hands the mode back to verdicts."""
    pipeline.research_mode = Mode(mode)
    pipeline.research_mode_source = Source.PERSON
    pipeline.research_mode_reason = None
    pipeline.research_mode_changed_at = now


def _set_mode(pipeline: AutoresearchPipeline, *, mode: str, source: str, reason: str | None, now: datetime) -> None:
    previous = pipeline.research_mode
    pipeline.research_mode = Mode(mode)
    pipeline.research_mode_source = source
    pipeline.research_mode_reason = reason
    pipeline.research_mode_changed_at = now
    pipeline.save(
        update_fields=[
            "research_mode",
            "research_mode_source",
            "research_mode_reason",
            "research_mode_changed_at",
            "updated_at",
        ]
    )
    logger.info(
        "autoresearch_research_mode_changed",
        pipeline_id=str(pipeline.pk),
        previous_mode=previous,
        mode=mode,
        source=source,
    )
