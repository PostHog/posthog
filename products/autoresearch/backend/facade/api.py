"""
Public facade for autoresearch.

Every consumer — this product's own presentation layer included — reaches autoresearch
data and behavior through this module. Functions take and return the frozen contracts in
``contracts.py``; ORM rows never leave.

Scope is set at the entry boundary, so every read and write here takes ``team_id`` and
filters on it. Business rules live in the modules behind this facade, not in the views.
"""

import json
import base64
import asyncio
import hashlib
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.utils import timezone as django_timezone

import structlog

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.models.user import User
from posthog.paging import Page, PageRequest
from posthog.queryset_paging import select_page
from posthog.storage.object_storage import ObjectStorageError

from products.actions.backend.facade.api import get_action, get_actions
from products.actions.backend.facade.contracts import ActionNotFound
from products.tasks.backend.facade.model_catalogue import REASONING_EFFORT_DISPLAY_NAMES, display_name_for_model

from ..dataset import templates as templates_module
from ..dataset.labeling import (
    POPULATION_KINDS as _POPULATION_KINDS,
    PREDICTION_EVENT_NAME as _PREDICTION_EVENT_NAME,
)
from ..dataset.templates import TemplateKey as _TemplateKey
from ..dataset.validation import (
    AutoresearchValidationErrorCode as _AutoresearchValidationErrorCode,
    ValidationWarningCode as _ValidationWarningCode,
    validate_pipeline_definition as _validate_pipeline_definition,
)
from ..evaluation.history import latest_validation_runs, realized_auc_trends
from ..evaluation.maturity import matures_at
from ..evaluation.segment_thresholds import (
    BASE_RATE_DATES,
    FIXED_LIKELY_THRESHOLD,
    LIKELY_LIFT,
    BaseRateSource,
    champion_score_calibration,
    segment_thresholds,
    training_base_rate,
)
from ..inference.failures import INFERENCE_WORKFLOW_TIMEOUT
from ..limits import (
    LIVE_PIPELINE_STATUSES,
    LimitSource,
    TeamLimits,
    check_live_pipeline_cap,
    check_training_budget,
    check_training_run_cap,
    limits_for_team,
    live_pipeline_count,
    set_training_spend_cap,
    training_run_usage,
    training_spend,
)
from ..models import (
    RESEARCH_INTERVAL_DAYS_CHOICES as _RESEARCH_INTERVAL_DAYS_CHOICES,
    AutoresearchIteration,
    AutoresearchModel,
    AutoresearchPipeline,
    AutoresearchRun,
    AutoresearchSuggestion,
    AutoresearchTrainingRun,
)
from ..query import measure_queries
from ..training import artifacts as artifact_store
from ..training.agent_model import (
    AUTORESEARCH_DEFAULT_MODEL,
    AgentModelError,
    agent_model_choices,
    resolve_agent_run_config,
    validate_agent_settings,
)
from ..training.evidence import SUMMARY_KEY as RESEARCH_EVIDENCE_SUMMARY_KEY
from ..training.explanation import (
    MAX_TOP_FEATURES as _MAX_TOP_FEATURES,
    FeatureDirection as _FeatureDirection,
    normalize_model_explanation,
)
from ..training.recipe_validation import RecipeValidationError, feature_sql_hints, validate_feature_sql, validate_recipe
from ..training.research_mode import set_mode_by_person
from ..training.schedule import VERDICT_APPLIED_SUMMARY_KEY, ScheduleRun, research_schedule, schedule_runs_for
from ..training.shadow_set import shadow_set_ids
from .contracts import (
    ActionTarget,
    AgentModelOption,
    AgentModelOptions,
    AgentReasoningEffortOption,
    ArtifactContent,
    ArtifactDeleteResult,
    ArtifactList,
    ArtifactNotFound,
    ArtifactStorageUnavailable,
    AutoresearchConflict,
    CalibrationBin,
    ConfusionByCutoff,
    ConfusionCounts,
    InvalidArtifactPath as InvalidArtifactPath,
    InvalidTarget,
    Iteration,
    IterationTrailEntry,
    LivePipelineCapReached,
    LiveTrainingRun,
    MaterializedFeatures,
    Model,
    OnlinePerformance,
    OnlinePerformanceRow,
    Pipeline,
    PipelineNotFound,
    PipelineValidation,
    PipelineWrite,
    PredictionCoverage,
    PredictionSegmentThresholds,
    ProjectLimits,
    RealizedAucPoint,
    ResearchEvidence,
    ResolvedTemplate,
    Run,
    StoredArtifact,
    Suggestion,
    SuggestionNotFound as SuggestionNotFound,
    TemplateInfo,
    TrainingBudgetReached,
    TrainingRun,
    TrainingRunCapReached,
    TrainingRunHistory,
    TrainingRunHistoryEntry,
    TrainingRunNotFound,
    TrainingSpendCapAboveCeiling,
    TrainingTrendPoint,
    ValidationWarning,
)

logger = structlog.get_logger(__name__)

AUTORESEARCH_FLAG = "autoresearch"


def flag_key() -> str:
    """The feature flag that gates every autoresearch surface."""
    return AUTORESEARCH_FLAG


# Where materialized training parquet lands inside the agent's sandbox. The agent reads
# these paths with pd.read_parquet — the rows never transit the model's context.
_AGENT_FEATURE_DIR = "/tmp/workspace/autoresearch/data"

# Every bundle file is capped at MAX_ARTIFACT_BYTES, so this also bounds the bundle's total size.
MAX_BUNDLE_FILES = 32

HISTORY_LIMIT_MAX = 20

REALIZED_AUC_TREND_DATES = 14

ONLINE_PERFORMANCE_DATES_DEFAULT = 60
ONLINE_PERFORMANCE_DATES_MAX = 180


def _as_uuid(value: str | UUID | None) -> UUID | None:
    """A pk from a URL as a UUID, or None when it cannot be one.

    An id that is not a UUID matches nothing, so callers filter it down to an empty result
    rather than letting the malformed value reach the database.
    """
    if value is None:
        return None
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


# ── Mappers ────────────────────────────────────────────────────────────────


def _champion_lift_at_10(champion: AutoresearchModel | None) -> float | None:
    """Lift in the top decile on the champion's latest validated prediction date.

    None when no scored person did the target on that date. Lift has no value without positives,
    and online validation stores 0.0 for it only as a fallback.
    """
    if champion is None:
        return None
    realized = (champion.metrics or {}).get("realized") or {}
    if realized.get("n_positive") == 0:
        return None
    lift = realized.get("lift_at_10")
    return float(lift) if isinstance(lift, int | float) else None


def _coverage_contract(coverage: Any) -> PredictionCoverage | None:
    """The ``metrics["coverage"]`` of a live champion run. None for a run that did not measure it."""
    return PredictionCoverage(**coverage) if isinstance(coverage, dict) else None


@frozen
class _PipelineActivity:
    champion_realized_auc_trend: list[RealizedAucPoint]
    champion_training_trend: list[TrainingTrendPoint]
    people_scored: int | None
    likely_count: int | None
    likely_threshold: float | None
    first_check_expected_at: datetime | None
    coverage: PredictionCoverage | None
    training_run_count: int
    experiment_count: int
    live_training_run: LiveTrainingRun | None
    schedule_runs: list[ScheduleRun]
    not_promoted_reason: str | None


def _best_so_far_trend(scores: Iterable[tuple[int, float | None]]) -> list[TrainingTrendPoint]:
    """Best holdout score up to each iteration, oldest first. Iterations before the first score are left out."""
    trend: list[TrainingTrendPoint] = []
    best: float | None = None
    for iteration_number, holdout_score in scores:
        if holdout_score is not None and (best is None or holdout_score > best):
            best = holdout_score
        if best is not None:
            trend.append(TrainingTrendPoint(iteration_number=iteration_number, best_holdout_score=best))
    return trend


def _task_url(task_id: UUID | None) -> str | None:
    return f"/tasks/{task_id}" if task_id else None


def _live_training_run(run: AutoresearchTrainingRun, iterations: list[AutoresearchIteration]) -> LiveTrainingRun:
    # The run's own counters land only at completion, so progress comes from the live iteration rows.
    trend = _best_so_far_trend((i.iteration_number, i.holdout_score) for i in iterations)
    return LiveTrainingRun(
        id=run.id,
        task_id=run.task_id,
        task_run_id=run.task_run_id,
        task_url=_task_url(run.task_id),
        iteration_budget=run.iteration_budget,
        experiment_count=len(iterations),
        best_holdout_score=trend[-1].best_holdout_score if trend else None,
        latest_agent_description=iterations[-1].agent_description if iterations else "",
        latest_summary=iterations[-1].summary if iterations else None,
        trend=trend,
    )


def _newest_completed_inference(team_id: int, pipeline_ids: list[UUID], field: str, **filters: Any) -> dict[UUID, Any]:
    """``field`` of the newest completed inference run per pipeline that matches ``filters``."""
    return dict(
        AutoresearchRun.objects.for_team(team_id)
        .filter(
            pipeline_id__in=pipeline_ids,
            run_type=AutoresearchRun.RunType.INFERENCE,
            status=AutoresearchRun.Status.COMPLETED,
            **filters,
        )
        .order_by("pipeline_id", F("completed_at").desc(nulls_last=True), "-created_at")
        .distinct("pipeline_id")
        .values_list("pipeline_id", field)
    )


def _champion_training_trends(
    team_id: int, champions: dict[UUID, AutoresearchModel]
) -> dict[UUID, list[TrainingTrendPoint]]:
    """Best-so-far holdout score per iteration of the run that trained each champion, oldest first."""
    pipeline_by_run = {c.source_training_run_id: p for p, c in champions.items() if c.source_training_run_id}
    scores: dict[UUID, list[tuple[int, float | None]]] = {}
    for training_run_id, iteration_number, holdout_score in (
        AutoresearchIteration.objects.for_team(team_id)
        .filter(training_run_id__in=list(pipeline_by_run))
        .order_by("training_run_id", "iteration_number")
        .values_list("training_run_id", "iteration_number", "holdout_score")
    ):
        scores.setdefault(training_run_id, []).append((iteration_number, holdout_score))
    trends = {pipeline_by_run[run_id]: _best_so_far_trend(run_scores) for run_id, run_scores in scores.items()}
    return {pipeline_id: trend for pipeline_id, trend in trends.items() if trend}


def _champion_likely_counts(team_id: int, champions: dict[UUID, AutoresearchModel]) -> dict[UUID, tuple[int, float]]:
    """Likely count and cut point of each champion's newest completed live run that recorded them."""
    return {
        pipeline_id: (count, threshold)
        for pipeline_id, count, threshold in AutoresearchRun.objects.for_team(team_id)
        .filter(
            model_id__in=[c.id for c in champions.values()],
            run_type=AutoresearchRun.RunType.INFERENCE,
            status=AutoresearchRun.Status.COMPLETED,
            metrics__has_key="likely_count",
        )
        .order_by("pipeline_id", F("completed_at").desc(nulls_last=True), "-created_at")
        .distinct("pipeline_id")
        .values_list("pipeline_id", "metrics__likely_count", "metrics__likely_threshold")
    }


def _first_checks_expected(team_id: int, champions: dict[UUID, AutoresearchModel]) -> dict[UUID, datetime]:
    """
    When online validation can first check each champion that no validation has checked yet.

    Validation checks every completed run a model emitted, shadow runs and backfills included,
    so the earliest of them sets the date.
    """
    pipeline_by_model = {c.id: p for p, c in champions.items() if not (c.metrics or {}).get("realized")}
    first_checks: dict[UUID, datetime] = {}
    for model_id, prediction_date, horizon_days in (
        AutoresearchRun.objects.for_team(team_id)
        .filter(
            model_id__in=list(pipeline_by_model),
            run_type=AutoresearchRun.RunType.INFERENCE,
            status=AutoresearchRun.Status.COMPLETED,
            rows_scored__gt=0,
            metrics__has_key="prediction_date",
        )
        .values_list("model_id", "metrics__prediction_date", "metrics__horizon_days")
    ):
        if not isinstance(horizon_days, int):
            continue
        check_at = matures_at(date.fromisoformat(prediction_date), horizon_days)
        pipeline_id = pipeline_by_model[model_id]
        if pipeline_id not in first_checks or check_at < first_checks[pipeline_id]:
            first_checks[pipeline_id] = check_at
    return first_checks


def _not_promoted_reasons(team_id: int, pipeline_ids: list[UUID]) -> dict[UUID, str]:
    """Why the best model of each pipeline's newest completed training run did not go live, when it did not."""
    if not pipeline_ids:
        return {}
    newest_completed_runs = (
        AutoresearchTrainingRun.objects.for_team(team_id)
        .filter(pipeline_id__in=pipeline_ids, status=AutoresearchTrainingRun.Status.COMPLETED)
        .order_by("pipeline_id", "-created_at")
        .distinct("pipeline_id")
        .values_list("id", flat=True)
    )
    reasons: dict[UUID, str] = {}
    for pipeline_id, reason in (
        AutoresearchModel.objects.for_team(team_id)
        .filter(source_training_run_id__in=list(newest_completed_runs), metrics__has_key="not_promoted_reason")
        .order_by("created_at")
        .values_list("pipeline_id", "metrics__not_promoted_reason")
    ):
        if isinstance(reason, str) and reason:
            reasons[pipeline_id] = reason
    return reasons


def _pipeline_activity(
    team_id: int, pipeline_ids: list[UUID], champions: dict[UUID, AutoresearchModel]
) -> dict[UUID, _PipelineActivity]:
    """Counts, live training progress and realized AUC trend per pipeline, in a fixed number of queries."""
    if not pipeline_ids:
        return {}
    training_run_counts = dict(
        AutoresearchTrainingRun.objects.for_team(team_id)
        .filter(pipeline_id__in=pipeline_ids)
        .values("pipeline_id")
        .annotate(n=Count("id"))
        .values_list("pipeline_id", "n")
    )
    experiment_counts = dict(
        AutoresearchIteration.objects.for_team(team_id)
        .filter(pipeline_id__in=pipeline_ids)
        .values("pipeline_id")
        .annotate(n=Count("id"))
        .values_list("pipeline_id", "n")
    )
    people_scored = _newest_completed_inference(team_id, pipeline_ids, "rows_scored", rows_scored__isnull=False)
    coverage = _newest_completed_inference(team_id, pipeline_ids, "metrics__coverage", metrics__has_key="coverage")
    live_runs = {
        run.pipeline_id: run
        for run in AutoresearchTrainingRun.objects.for_team(team_id)
        .filter(
            pipeline_id__in=pipeline_ids,
            status__in=[AutoresearchTrainingRun.Status.PENDING, AutoresearchTrainingRun.Status.RUNNING],
        )
        .order_by("pipeline_id", "-created_at")
        .distinct("pipeline_id")
    }
    live_iterations: dict[UUID, list[AutoresearchIteration]] = {}
    for iteration in (
        AutoresearchIteration.objects.for_team(team_id)
        .filter(training_run_id__in=[run.id for run in live_runs.values()])
        .only("training_run_id", "iteration_number", "holdout_score", "agent_description", "summary")
        .order_by("training_run_id", "iteration_number")
    ):
        live_iterations.setdefault(iteration.training_run_id, []).append(iteration)
    trends = realized_auc_trends(
        team_id,
        {pipeline_id: champion.id for pipeline_id, champion in champions.items()},
        dates=REALIZED_AUC_TREND_DATES,
    )
    training_trends = _champion_training_trends(team_id, champions)
    likely_counts = _champion_likely_counts(team_id, champions)
    first_checks = _first_checks_expected(team_id, champions)
    schedule_runs = schedule_runs_for(pipeline_ids, team_id)
    not_promoted_reasons = _not_promoted_reasons(team_id, [pid for pid in pipeline_ids if pid not in champions])
    return {
        pipeline_id: _PipelineActivity(
            champion_realized_auc_trend=[
                RealizedAucPoint(prediction_date=d, realized_auc=auc) for d, auc in trends.get(pipeline_id, [])
            ],
            champion_training_trend=training_trends.get(pipeline_id, []),
            people_scored=people_scored.get(pipeline_id),
            likely_count=likely_counts[pipeline_id][0] if pipeline_id in likely_counts else None,
            likely_threshold=likely_counts[pipeline_id][1] if pipeline_id in likely_counts else None,
            first_check_expected_at=first_checks.get(pipeline_id),
            coverage=_coverage_contract(coverage.get(pipeline_id)),
            training_run_count=training_run_counts.get(pipeline_id, 0),
            experiment_count=experiment_counts.get(pipeline_id, 0),
            live_training_run=(
                _live_training_run(live_runs[pipeline_id], live_iterations.get(live_runs[pipeline_id].id, []))
                if pipeline_id in live_runs
                else None
            ),
            schedule_runs=schedule_runs.get(pipeline_id, []),
            not_promoted_reason=not_promoted_reasons.get(pipeline_id),
        )
        for pipeline_id in pipeline_ids
    }


def _pipeline_to_contract(
    row: AutoresearchPipeline,
    *,
    champion: AutoresearchModel | None = None,
    activity: _PipelineActivity,
) -> Pipeline:
    schedule = research_schedule(
        research_interval_days=row.research_interval_days,
        pipeline_created_at=row.created_at,
        runs=activity.schedule_runs,
        research_mode=row.research_mode,
    )
    agent_config = resolve_agent_run_config(row.agent_model, row.agent_reasoning_effort)
    return Pipeline(
        id=row.id,
        name=row.name,
        description=row.description,
        target_event=row.target_event,
        # A row created outside the API keeps the column default ({}); it means the bare event
        # target, which is the shape the read schema declares.
        target_definition=row.target_definition or {"type": "event"},
        horizon_days=row.horizon_days,
        training_lookback_days=row.training_lookback_days,
        training_population=row.training_population or {},
        inference_population=row.inference_population or {},
        cadence_days=row.cadence_days,
        iteration_budget=row.iteration_budget,
        # The column is nullable (an admin can clear it); read that as no budget left
        # rather than widening the contract type.
        iteration_budget_remaining=row.iteration_budget_remaining or 0,
        iterations_per_run=row.iterations_per_run,
        research_interval_days=row.research_interval_days,
        agent_model=row.agent_model,
        agent_reasoning_effort=row.agent_reasoning_effort,
        effective_agent_model=agent_config.model,
        effective_agent_reasoning_effort=agent_config.reasoning_effort,
        training_phase=schedule.phase,
        next_research_at=schedule.next_research_at,
        research_backoff_failed_runs=schedule.backoff_failed_runs,
        research_mode=row.research_mode,
        research_mode_source=row.research_mode_source,
        research_mode_reason=row.research_mode_reason,
        research_mode_changed_at=row.research_mode_changed_at,
        not_promoted_reason=(
            activity.not_promoted_reason
            if row.status == AutoresearchPipeline.Status.BOOTSTRAPPING and champion is None
            else None
        ),
        success_auc=row.success_auc,
        plateau_iterations=row.plateau_iterations,
        output_person_property=row.output_person_property,
        write_person_property=row.write_person_property,
        status=row.status,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_scored_at=row.last_scored_at,
        champion_holdout_auc=champion.holdout_score if champion else None,
        champion_realized_auc=champion.realized_score if champion else None,
        champion_lift_at_10=_champion_lift_at_10(champion),
        champion_is_preliminary=champion.is_preliminary if champion else None,
        champion_realized_auc_trend=activity.champion_realized_auc_trend,
        champion_training_trend=activity.champion_training_trend,
        people_scored=activity.people_scored,
        likely_count=activity.likely_count,
        likely_threshold=activity.likely_threshold,
        first_check_expected_at=activity.first_check_expected_at,
        coverage=activity.coverage,
        training_run_count=activity.training_run_count,
        experiment_count=activity.experiment_count,
        live_training_run=activity.live_training_run,
    )


def _pipeline_with_champion(row: AutoresearchPipeline) -> Pipeline:
    champion = row.models.filter(role=AutoresearchModel.Role.CHAMPION).order_by("-created_at").first()
    activity = _pipeline_activity(row.team_id, [row.id], {row.id: champion} if champion else {})
    return _pipeline_to_contract(row, champion=champion, activity=activity[row.id])


def _model_to_contract(row: AutoresearchModel, *, in_shadow_set: bool) -> Model:
    return Model(
        id=row.id,
        pipeline=row.pipeline_id,
        role=row.role,
        recipe_hash=row.recipe_hash,
        model_recipe=row.model_recipe or {},
        model_explanation=normalize_model_explanation(row.model_explanation),
        holdout_score=row.holdout_score,
        realized_score=row.realized_score,
        calibration_error=row.calibration_error,
        metrics=row.metrics or {},
        source_training_run=row.source_training_run_id,
        agent_description=row.agent_description,
        trained_on_start=row.trained_on_start,
        trained_on_end=row.trained_on_end,
        is_preliminary=row.is_preliminary,
        promoted_at=row.promoted_at,
        archived_at=row.archived_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        in_shadow_set=in_shadow_set,
    )


def _iteration_trail_entry(row: AutoresearchIteration) -> IterationTrailEntry:
    return IterationTrailEntry(
        iteration_number=row.iteration_number,
        status=row.status,
        holdout_score=row.holdout_score,
        train_score=row.train_score,
        agent_description=row.agent_description,
        summary=row.summary,
        headline=row.headline,
        model_spec=row.model_spec or {},
        recipe_snapshot=row.recipe_snapshot or {},
    )


def _research_evidence(summary: dict[str, Any] | None) -> ResearchEvidence | None:
    """The evidence completion stored in the run summary. None for an open run, a run completed
    before the evidence existed, and a run whose evidence could not be computed."""
    stored = (summary or {}).get(RESEARCH_EVIDENCE_SUMMARY_KEY)
    if not isinstance(stored, dict):
        return None
    try:
        first_outcome_due = stored.get("first_outcome_due")
        return ResearchEvidence(
            research_runs_since_gain=stored["research_runs_since_gain"],
            champion_validated_dates=stored["champion_validated_dates"],
            first_outcome_due=date.fromisoformat(first_outcome_due) if first_outcome_due else None,
            consecutive_failed_runs=stored["consecutive_failed_runs"],
        )
    except (KeyError, TypeError, ValueError):
        logger.warning("autoresearch_research_evidence_unreadable")
        return None


def _verdict_applied(row: AutoresearchTrainingRun) -> bool | None:
    """Whether completion applied the run's verdict to the pipeline's research mode. None when the run
    has no verdict, or completed before verdicts were applied."""
    applied = (row.summary or {}).get(VERDICT_APPLIED_SUMMARY_KEY)
    return applied if row.verdict is not None and isinstance(applied, bool) else None


def _training_run_to_contract(row: AutoresearchTrainingRun) -> TrainingRun:
    return TrainingRun(
        id=row.id,
        pipeline=row.pipeline_id,
        task_id=row.task_id,
        task_run_id=row.task_run_id,
        task_url=_task_url(row.task_id),
        status=row.status,
        kickoff_reason=row.kickoff_reason,
        agent_runtime_adapter=row.agent_runtime_adapter,
        agent_model=row.agent_model,
        agent_model_label=display_name_for_model(row.agent_model) if row.agent_model else None,
        agent_reasoning_effort=row.agent_reasoning_effort,
        iteration_budget=row.iteration_budget,
        iteration_count=row.iteration_count,
        best_holdout_score=row.best_holdout_score,
        summary=row.summary or None,
        reader_summary=row.reader_summary,
        headline=row.headline,
        next_steps=row.next_steps,
        verdict=row.verdict,
        verdict_reason=row.verdict_reason,
        verdict_next_run_in_days=row.verdict_next_run_in_days,
        verdict_applied=_verdict_applied(row),
        research_evidence=_research_evidence(row.summary),
        iterations=[_iteration_trail_entry(i) for i in row.iterations.all()],
        error=row.error,
        started_at=row.started_at,
        completed_at=row.completed_at,
        created_at=row.created_at,
    )


def _iteration_to_contract(row: AutoresearchIteration) -> Iteration:
    return Iteration(
        id=row.id,
        pipeline=row.pipeline_id,
        training_run=row.training_run_id,
        iteration_number=row.iteration_number,
        recipe_hash=row.recipe_hash,
        recipe_snapshot=row.recipe_snapshot or {},
        model_spec=row.model_spec or {},
        train_score=row.train_score,
        holdout_score=row.holdout_score,
        status=row.status,
        agent_description=row.agent_description,
        summary=row.summary,
        headline=row.headline,
        agent_confidence=row.agent_confidence,
        parent_suggestion=row.parent_suggestion_id,
        baseline_of_model=row.baseline_of_model_id,
        created_at=row.created_at,
    )


def _suggestion_to_contract(row: AutoresearchSuggestion) -> Suggestion:
    return Suggestion(
        id=row.id,
        pipeline=row.pipeline_id,
        prompt=row.prompt,
        priority=row.priority,
        status=row.status,
        source=row.source,
        agent_response=row.agent_response,
        created_by=row.created_by,
        linked_iteration_ids=[iteration.id for iteration in row.iterations.all()],
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _run_to_contract(row: AutoresearchRun) -> Run:
    return Run(
        id=row.id,
        pipeline=row.pipeline_id,
        model=row.model_id,
        run_type=row.run_type,
        status=row.status,
        rows_scored=row.rows_scored,
        metrics=row.metrics or {},
        coverage=_coverage_contract((row.metrics or {}).get("coverage")),
        error=row.error,
        started_at=row.started_at,
        completed_at=row.completed_at,
        created_at=row.created_at,
    )


# ── Row lookups (internal) ─────────────────────────────────────────────────


def _pipeline_row(team_id: int, pipeline_id: str | UUID, *, live_only: bool = False) -> AutoresearchPipeline:
    """One pipeline in this team.

    ``live_only`` excludes archived rows, which is what the pipeline's own detail routes do: an
    archived pipeline is gone as far as they are concerned, so acting on one is a 404 rather than
    a refusal that admits it exists. Routes nested under a pipeline id keep seeing archived rows,
    so they can explain why the write is refused.
    """
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        raise PipelineNotFound("Pipeline not found.")
    qs = AutoresearchPipeline.objects.for_team(team_id)
    if live_only:
        qs = qs.exclude(status=AutoresearchPipeline.Status.ARCHIVED)
    try:
        return qs.get(pk=pipeline_uuid)
    except AutoresearchPipeline.DoesNotExist:
        raise PipelineNotFound("Pipeline not found.")


def _training_run_row(
    team_id: int,
    training_run_id: str | UUID,
    *,
    pipeline_id: str | UUID | None = None,
    with_iterations: bool = True,
    for_update: bool = False,
) -> AutoresearchTrainingRun:
    """One training run in this team, and under ``pipeline_id`` when the route names one.

    ``for_update`` locks the run row only, not the joined pipeline row, which other claims lock.
    """
    training_run_uuid = _as_uuid(training_run_id)
    if training_run_uuid is None:
        raise TrainingRunNotFound("Training run not found.")
    qs = AutoresearchTrainingRun.objects.for_team(team_id).select_related("pipeline")
    if with_iterations:
        qs = qs.prefetch_related("iterations")
    if for_update:
        qs = qs.select_for_update(of=("self",))
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    try:
        return qs.get(pk=training_run_uuid)
    except AutoresearchTrainingRun.DoesNotExist:
        raise TrainingRunNotFound("Training run not found.")


# ── Pipelines ──────────────────────────────────────────────────────────────


def list_pipelines(team_id: int, page: PageRequest) -> Page[Pipeline]:
    """One page of the team's non-archived pipelines, newest first, plus the total count."""
    qs = (
        AutoresearchPipeline.objects.for_team(team_id)
        .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
        .select_related("created_by")
        .order_by("-created_at")
    )
    rows = select_page(qs, page)
    champions: dict[UUID, AutoresearchModel] = {}
    for model in (
        AutoresearchModel.objects.for_team(team_id)
        .filter(pipeline_id__in=[row.id for row in rows.results], role=AutoresearchModel.Role.CHAMPION)
        .order_by("-created_at")
    ):
        champions.setdefault(model.pipeline_id, model)
    activity = _pipeline_activity(team_id, [row.id for row in rows.results], champions)
    return rows.map(lambda row: _pipeline_to_contract(row, champion=champions.get(row.id), activity=activity[row.id]))


def get_pipeline(team_id: int, pipeline_id: str | UUID) -> Pipeline:
    return _pipeline_with_champion(_pipeline_row(team_id, pipeline_id, live_only=True))


def pipeline_writes_person_property(team_id: int, pipeline_id: str | UUID) -> bool:
    """Whether a live pipeline writes its output property, so archiving or deleting it starts a cleanup."""
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        return False
    return (
        AutoresearchPipeline.objects.for_team(team_id)
        .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
        .filter(pk=pipeline_uuid, write_person_property=True)
        .exists()
    )


def create_pipeline(team_id: int, *, fields: dict[str, Any], created_by: Any) -> Pipeline:
    row = AutoresearchPipeline.objects.create(
        team_id=team_id,
        created_by=created_by,
        iteration_budget_remaining=fields.get("iteration_budget", 50),
        **fields,
    )
    return _pipeline_with_champion(row)


# Fields a trained model was fit against. The serializer freezes them once a model exists, and
# `update_pipeline` freezes them while a run is live, before the first model exists.
MODEL_DEFINING_FIELDS = (
    "target_event",
    "target_definition",
    "horizon_days",
    "training_lookback_days",
    "training_population",
    "inference_population",
)


def _changes_model_definition(row: AutoresearchPipeline, fields: dict[str, Any]) -> bool:
    for name in MODEL_DEFINING_FIELDS:
        if name not in fields:
            continue
        current, new = getattr(row, name), fields[name]
        if name == "target_definition":
            # An empty stored definition and the normalized {"type": "event"} mean the same thing.
            current, new = current or {"type": "event"}, new or {"type": "event"}
        if current != new:
            return True
    return False


def update_pipeline(
    team_id: int, pipeline_id: str | UUID, *, fields: dict[str, Any], user_id: int | None = None
) -> Pipeline:
    """Update a pipeline. Refuses a change to what it predicts while a run is live or once a model exists.

    The row lock serializes this with ``start_training``, so a run cannot start between the
    live-run check and the write, and a concurrent delete waits instead of racing the save.

    Turning ``write_person_property`` off starts a cleanup that removes the output property from persons.

    A ``research_mode`` in ``fields`` is a person's choice: it records the person as its source, so no
    verdict changes it. ``search`` hands the mode back to verdicts from the next run.
    """
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        raise PipelineNotFound("Pipeline not found.")
    with transaction.atomic():
        try:
            row = (
                AutoresearchPipeline.objects.for_team(team_id)
                .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
                .select_for_update()
                .get(pk=pipeline_uuid)
            )
        except AutoresearchPipeline.DoesNotExist:
            raise PipelineNotFound("Pipeline not found.")
        if _changes_model_definition(row, fields):
            if _has_live_training_run(team_id, row):
                raise AutoresearchConflict(
                    "A training run is in progress. Wait for it to finish before changing what the pipeline predicts."
                )
            # Rechecked under the lock: a run can complete and create a model after the serializer's check.
            if AutoresearchModel.objects.for_team(team_id).filter(pipeline=row).exists():
                raise AutoresearchConflict(
                    "What the pipeline predicts cannot change after a model has been trained. "
                    "Create a new pipeline to predict a different target."
                )
        renames_property = (
            fields.get("output_person_property", row.output_person_property) != row.output_person_property
        )
        # A rename while writing would leave the old property on persons with no cleanup to remove it.
        if row.write_person_property and fields.get("write_person_property", True) and renames_property:
            raise AutoresearchConflict(
                "Turn off writing scores to person profiles before you rename the person property. "
                "Turning it off removes the old property from the people this model scored."
            )
        stops_writing = row.write_person_property and fields.get("write_person_property") is False
        cleanup_property = row.output_person_property
        update_fields = [*fields]
        if "research_mode" in fields:
            set_mode_by_person(row, mode=fields["research_mode"], now=django_timezone.now())
            update_fields += ["research_mode_source", "research_mode_reason", "research_mode_changed_at"]
        for key, value in fields.items():
            setattr(row, key, value)
        # Only the request's fields, so the write never touches a column the request did not set.
        row.save(update_fields=[*update_fields, "updated_at"])
        if stops_writing:
            _queue_property_cleanup(row, output_property=cleanup_property, user_id=user_id)
    return _pipeline_with_champion(row)


def delete_pipeline(team_id: int, pipeline_id: str | UUID, *, user_id: int | None = None) -> None:
    """Delete a pipeline and its rows. Refused while a training run is live.

    The TaskRun is linked only by id, so a cascade would leave its paid sandbox running with
    nothing to report to. A pipeline that wrote its output property starts a cleanup, which
    records no run because the runs go with the pipeline.
    """
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        raise PipelineNotFound("Pipeline not found.")
    with transaction.atomic():
        try:
            row = (
                AutoresearchPipeline.objects.for_team(team_id)
                .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
                .select_for_update()
                .get(pk=pipeline_uuid)
            )
        except AutoresearchPipeline.DoesNotExist:
            raise PipelineNotFound("Pipeline not found.")
        if _has_live_training_run(team_id, row):
            raise AutoresearchConflict("A training run is in progress. Wait for it to finish before deleting.")
        if row.write_person_property:
            _queue_property_cleanup(row, output_property=row.output_person_property, user_id=user_id, record_run=False)
        row.delete()


# Pause and resume only toggle a live pipeline. A pipeline that has no champion yet (draft,
# bootstrapping) cannot pause, so resume can never mark an untrained pipeline live.
_STATUS_TRANSITION_SOURCES: dict[str, frozenset[str]] = {
    AutoresearchPipeline.Status.PAUSED: frozenset({AutoresearchPipeline.Status.RUNNING}),
    AutoresearchPipeline.Status.RUNNING: frozenset({AutoresearchPipeline.Status.PAUSED}),
}


def set_pipeline_status(team_id: int, pipeline_id: str | UUID, *, status: str, user_id: int | None = None) -> Pipeline:
    """Archive, pause, or resume a pipeline.

    The row lock serializes this with a concurrent lifecycle change and with ``start_training``,
    so a stale read cannot revive an archived pipeline, and archival cannot race a new run.
    Archiving a pipeline that writes its output property starts a cleanup.

    Raises ``LivePipelineCapReached`` when resuming would take the project over its live pipeline limit.
    """
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        raise PipelineNotFound("Pipeline not found.")
    # The flag read can call out, so it runs before the row lock is taken.
    limits = limits_for_team(team_id) if status in LIVE_PIPELINE_STATUSES else None
    with transaction.atomic():
        try:
            row = (
                AutoresearchPipeline.objects.for_team(team_id)
                .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
                .select_for_update()
                .get(pk=pipeline_uuid)
            )
        except AutoresearchPipeline.DoesNotExist:
            raise PipelineNotFound("Pipeline not found.")
        sources = _STATUS_TRANSITION_SOURCES.get(status)
        if sources is not None and row.status not in sources:
            raise AutoresearchConflict(f"Cannot change a {row.status} pipeline to {status}.")
        if status == AutoresearchPipeline.Status.ARCHIVED and _has_live_training_run(team_id, row):
            # Archival would leave the sandbox writing to, and promoting on, a pipeline nobody sees.
            raise AutoresearchConflict("A training run is in progress. Wait for it to finish before archiving.")
        if limits is not None and row.status not in LIVE_PIPELINE_STATUSES:
            _require_live_pipeline_slot(team_id, limits)
        row.status = status
        row.save(update_fields=["status", "updated_at"])
        if status == AutoresearchPipeline.Status.ARCHIVED and row.write_person_property:
            _queue_property_cleanup(row, output_property=row.output_person_property, user_id=user_id)
    return _pipeline_with_champion(row)


def _require_live_pipeline_slot(team_id: int, limits: TeamLimits) -> None:
    """Refuse a pipeline going live when the project is at its limit. Call inside ``transaction.atomic()``."""
    if cap := check_live_pipeline_cap(team_id, limits):
        raise LivePipelineCapReached(used=cap.used, limit=cap.limit)


def get_project_limits(team_id: int) -> ProjectLimits:
    """The project's limits and current usage, for display. Takes no lock, so it can be stale by one run."""
    limits = limits_for_team(team_id)
    training = training_run_usage(team_id, limits)
    spend = training_spend(team_id, limits)
    return ProjectLimits(
        max_training_runs_per_day=limits.max_training_runs_per_day,
        training_runs_used=training.used,
        next_slot_at=training.next_slot_at,
        max_iterations_per_run=limits.max_iterations_per_run,
        max_live_pipelines=limits.max_live_pipelines,
        live_pipelines=live_pipeline_count(team_id),
        max_training_spend_usd_per_month=limits.max_training_spend_usd_per_month,
        training_spend_ceiling_usd_per_month=limits.training_spend_ceiling_usd_per_month,
        training_spend_usd=spend.spent_usd,
        training_spend_resets_at=spend.resets_at,
        max_training_runs_per_day_source=limits.sources.max_training_runs_per_day,
        max_iterations_per_run_source=limits.sources.max_iterations_per_run,
        max_live_pipelines_source=limits.sources.max_live_pipelines,
        max_training_spend_usd_per_month_source=limits.sources.max_training_spend_usd_per_month,
    )


def set_project_training_spend_cap(team_id: int, cap_usd: int | None) -> ProjectLimits:
    """Store the project's own monthly training spend cap, and return the limits it now has.

    ``None`` clears the cap, so the staff ceiling applies. A cap above the ceiling raises
    ``TrainingSpendCapAboveCeiling``, so a project cannot store a cap that would never apply.
    """
    refused = set_training_spend_cap(team_id, cap_usd)
    if refused is not None:
        raise TrainingSpendCapAboveCeiling(ceiling_usd=refused.ceiling_usd)
    return get_project_limits(team_id)


def _queue_property_cleanup(
    row: AutoresearchPipeline, *, output_property: str, user_id: int | None, record_run: bool = True
) -> None:
    """Start the cleanup workflow once the caller's transaction commits, so it reads the committed setting."""
    if not output_property:
        return
    run = (
        AutoresearchRun.objects.create(
            pipeline=row,
            run_type=AutoresearchRun.RunType.PROPERTY_CLEANUP,
            status=AutoresearchRun.Status.PENDING,
            started_at=django_timezone.now(),
            metrics={"output_person_property": output_property},
        )
        if record_run
        else None
    )
    # Read the ids now: a deleted row has no pk by the time the commit callback runs.
    team_id, pipeline_id, written_since = row.team_id, str(row.pk), row.created_at.isoformat()
    transaction.on_commit(
        lambda: _start_property_cleanup(
            team_id=team_id,
            pipeline_id=pipeline_id,
            output_property=output_property,
            written_since=written_since,
            run=run,
            user_id=user_id,
        )
    )


def _start_property_cleanup(
    *,
    team_id: int,
    pipeline_id: str,
    output_property: str,
    written_since: str,
    run: AutoresearchRun | None,
    user_id: int | None,
) -> None:
    # The Temporal client and the workflow module load only when a cleanup starts.
    from posthog.temporal.common.client import sync_connect  # noqa: PLC0415

    from ..temporal.workflows import (  # noqa: PLC0415
        PROPERTY_CLEANUP_WORKFLOW_TIMEOUT,
        AutoresearchPropertyCleanupWorkflow,
        PropertyCleanupWorkflowInput,
        property_cleanup_workflow_id,
    )

    try:
        client = sync_connect()
        asyncio.run(
            client.start_workflow(
                AutoresearchPropertyCleanupWorkflow.run,
                PropertyCleanupWorkflowInput(
                    pipeline_id=pipeline_id,
                    team_id=team_id,
                    output_property=output_property,
                    written_since=written_since,
                    run_id=str(run.pk) if run else None,
                    user_id=user_id,
                ),
                id=property_cleanup_workflow_id(pipeline_id, str(run.pk) if run else str(uuid4())),
                task_queue=settings.AUTORESEARCH_TASK_QUEUE,
                execution_timeout=PROPERTY_CLEANUP_WORKFLOW_TIMEOUT,
            )
        )
    except Exception as exc:
        logger.exception("autoresearch_property_cleanup_start_failed", pipeline_id=pipeline_id)
        if run is not None:
            AutoresearchRun.objects.for_team(team_id).filter(pk=run.pk).update(
                status=AutoresearchRun.Status.FAILED,
                error=f"Could not start the property cleanup: {exc}"[:2000],
                completed_at=django_timezone.now(),
            )


def _has_live_training_run(team_id: int, pipeline: AutoresearchPipeline) -> bool:
    return (
        AutoresearchTrainingRun.objects.for_team(team_id)
        .filter(
            pipeline=pipeline,
            status__in=[AutoresearchTrainingRun.Status.PENDING, AutoresearchTrainingRun.Status.RUNNING],
        )
        .exists()
    )


def pipeline_has_models(team_id: int, pipeline_id: str | UUID) -> bool:
    """Whether any model has been trained for this pipeline yet.

    The model-defining fields freeze once this is true — scoring keeps loading the trained
    artifact, so changing them would silently answer a different question.
    """
    return _pipeline_row(team_id, pipeline_id, live_only=True).models.exists()


def get_pipeline_definition(team_id: int, pipeline_id: str | UUID) -> PipelineWrite:
    """The stored values of the fields a write body can carry, for change detection."""
    row = _pipeline_row(team_id, pipeline_id)
    return PipelineWrite(
        name=row.name,
        description=row.description,
        target_event=row.target_event,
        target_definition=row.target_definition or {},
        horizon_days=row.horizon_days,
        training_lookback_days=row.training_lookback_days,
        training_population=row.training_population or {},
        inference_population=row.inference_population or {},
        cadence_days=row.cadence_days,
        iteration_budget=row.iteration_budget,
        iterations_per_run=row.iterations_per_run,
        research_interval_days=row.research_interval_days,
        agent_model=row.agent_model,
        agent_reasoning_effort=row.agent_reasoning_effort,
        success_auc=row.success_auc,
        plateau_iterations=row.plateau_iterations,
        output_person_property=row.output_person_property,
        write_person_property=row.write_person_property,
    )


def output_person_property_taken(team_id: int, value: str, *, exclude_pipeline_id: str | UUID | None = None) -> bool:
    """Whether a live pipeline on this team already writes to that person property.

    Two pipelines writing the same property would clobber each other's scores.
    """
    qs = AutoresearchPipeline.objects.for_team(team_id).filter(output_person_property=value)
    qs = qs.exclude(status=AutoresearchPipeline.Status.ARCHIVED)
    if exclude_pipeline_id is not None:
        qs = qs.exclude(pk=str(exclude_pipeline_id))
    return qs.exists()


def resolve_action_target(project_id: int, action_id: Any) -> ActionTarget:
    """Resolve an action target, scoped to the project.

    Actions live on the project's root team, so the lookup matches the labeler's
    (``team__project_id``) rather than the pipeline's own team, which would miss them from
    any other environment of the project.

    Raises ``PipelineNotFound`` when the action is missing, soft-deleted, or belongs to another
    project, so a foreign action id cannot be probed through this endpoint, and ``InvalidTarget``
    when a step could match the product's own prediction event: the labeler and online
    validation exclude that event from every scan, so such a target could never be
    observed as an outcome.
    """
    try:
        action = get_action(action_id=action_id, project_id=project_id, include_deleted=False)
    except (ActionNotFound, ValueError, TypeError, OverflowError):
        raise PipelineNotFound(f"Action {action_id} was not found in this project.")
    step_events = action.get_step_events()
    if any(event is None or event == PREDICTION_EVENT_NAME for event in step_events):
        raise InvalidTarget(
            f"Action {action_id} has a step that can match '{PREDICTION_EVENT_NAME}'. "
            "Every step of a target action must name an event other than the prediction event."
        )
    return ActionTarget(
        id=action.id, name=action.name or "", team_id=action.team_id, created_by_id=action.created_by_id
    )


# ── Training agent model ───────────────────────────────────────────────────


def list_agent_model_options() -> AgentModelOptions:
    choices = agent_model_choices()
    default = resolve_agent_run_config(None, None)
    return AgentModelOptions(
        default_model=default.model,
        default_model_label=display_name_for_model(AUTORESEARCH_DEFAULT_MODEL),
        default_reasoning_effort=default.reasoning_effort,
        models=[
            AgentModelOption(
                model=choice.model,
                label=choice.label,
                runtime_adapter=choice.runtime_adapter,
                supported_efforts=[
                    AgentReasoningEffortOption(value=effort, label=REASONING_EFFORT_DISPLAY_NAMES.get(effort, effort))
                    for effort in choice.supported_efforts
                ],
                cost_multiplier=choice.cost_multiplier,
            )
            for choice in choices
        ],
    )


def agent_settings_error(model: str | None, reasoning_effort: str | None) -> str | None:
    """Why this model and effort cannot be stored on a pipeline, or None when they can."""
    try:
        validate_agent_settings(model, reasoning_effort)
    except AgentModelError as exc:
        return str(exc)
    return None


# ── Validation and templates ───────────────────────────────────────────────


def list_templates() -> list[TemplateInfo]:
    return [
        TemplateInfo(
            key=t.key,
            display_name=t.display_name,
            description=t.description,
            default_horizon_days=t.default_horizon_days,
            requires_user_event=t.requires_user_event,
            requires_activity_resolution=t.requires_activity_resolution,
            notes=t.notes,
        )
        for t in templates_module.TEMPLATES.values()
    ]


def resolve_template(
    team_id: int,
    *,
    template_key: str,
    target_event_override: str | None = None,
    horizon_days_override: int | None = None,
    user: User,
) -> ResolvedTemplate:
    team = Team.objects.get(pk=team_id)
    try:
        resolved = templates_module.resolve_template(
            team=team,
            template_key=template_key,
            target_event_override=target_event_override,
            horizon_days_override=horizon_days_override,
            user=user,
        )
    except ValueError as exc:
        raise AutoresearchConflict(str(exc)) from exc
    return ResolvedTemplate(
        template_key=resolved.template_key,
        display_name=resolved.display_name,
        description=resolved.description,
        suggested_name=resolved.suggested_name,
        target_event=resolved.target_event,
        resolved_activity_event=resolved.resolved_activity_event,
        activity_event_alternatives=list(resolved.activity_event_alternatives),
        horizon_days=resolved.horizon_days,
        training_lookback_days=resolved.training_lookback_days,
        training_population=resolved.training_population,
        inference_population=resolved.inference_population,
        output_person_property=resolved.output_person_property,
        notes=resolved.notes,
    )


def validate_definition(
    team_id: int,
    *,
    target_event: str,
    target_definition: dict[str, Any],
    horizon_days: int,
    training_lookback_days: int,
    training_population: dict[str, Any],
    inference_population: dict[str, Any],
    user: User,
) -> PipelineValidation:
    team = Team.objects.get(pk=team_id)
    result = _validate_pipeline_definition(
        team=team,
        target_event=target_event,
        target_definition=target_definition,
        horizon_days=horizon_days,
        training_lookback_days=training_lookback_days,
        training_population=training_population,
        inference_population=inference_population,
        user=user,
    )
    return PipelineValidation(
        can_proceed=result.can_proceed,
        requires_acknowledgement=result.requires_acknowledgement,
        estimated_training_rows=result.estimated_training_rows,
        positive_count=result.positive_count,
        negative_count=result.negative_count,
        base_rate=result.base_rate,
        inference_population_size=result.inference_population_size,
        warnings=[ValidationWarning(code=w.code, message=w.message, severity=w.severity) for w in result.warnings],
        error=result.error,
        error_code=result.error_code.value if result.error_code else None,
    )


def validate_features_sql(features_sql: str) -> None:
    """Raise ``AutoresearchConflict`` if the agent's feature SQL is not a safe read-only SELECT."""
    try:
        validate_feature_sql(features_sql)
    except RecipeValidationError as exc:
        raise AutoresearchConflict(str(exc)) from exc


# ── Models ─────────────────────────────────────────────────────────────────


def list_models(team_id: int, *, pipeline_id: str | UUID | None, page: PageRequest) -> Page[Model]:
    qs = AutoresearchModel.objects.for_team(team_id).order_by("-created_at")
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    rows = select_page(qs, page)
    in_shadow = shadow_set_ids(team_id, {row.pipeline_id for row in rows.results})
    return rows.map(lambda row: _model_to_contract(row, in_shadow_set=row.pk in in_shadow))


def get_model(team_id: int, model_id: str | UUID, *, pipeline_id: str | UUID | None = None) -> Model | None:
    model_uuid = _as_uuid(model_id)
    if model_uuid is None:
        return None
    qs = AutoresearchModel.objects.for_team(team_id).filter(pk=model_uuid)
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    row = qs.first()
    if row is None:
        return None
    return _model_to_contract(row, in_shadow_set=row.pk in shadow_set_ids(team_id, {row.pipeline_id}))


# ── Operational runs ───────────────────────────────────────────────────────


def list_runs(team_id: int, *, pipeline_id: str | UUID | None, page: PageRequest) -> Page[Run]:
    qs = AutoresearchRun.objects.for_team(team_id).order_by("-created_at")
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    return select_page(qs, page).map(_run_to_contract)


def get_run(team_id: int, run_id: str | UUID, *, pipeline_id: str | UUID | None = None) -> Run | None:
    run_uuid = _as_uuid(run_id)
    if run_uuid is None:
        return None
    qs = AutoresearchRun.objects.for_team(team_id).filter(pk=run_uuid)
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    row = qs.first()
    return _run_to_contract(row) if row else None


def _require_resolvable_target(pipeline: AutoresearchPipeline) -> None:
    """Refuse an action target whose action was deleted or lost its steps since training.

    Not every scoring path resolves the action, so a stale one must be caught here rather than
    left to whichever runner happens to read it.
    """
    definition = pipeline.target_definition or {}
    if definition.get("type") != "action":
        return
    action_id = definition.get("action_id")
    action = (
        next(
            iter(get_actions(action_ids=[action_id], project_id=pipeline.team.project_id, include_deleted=False)),
            None,
        )
        if isinstance(action_id, int)
        else None
    )
    if action is None or not action.get_step_events():
        raise AutoresearchConflict("The pipeline's target action no longer exists or has no steps.")


class _InferenceAlreadyStarted(Exception):
    pass


def _running_inference_run(team_id: int, pipeline: AutoresearchPipeline) -> AutoresearchRun | None:
    return (
        AutoresearchRun.objects.for_team(team_id)
        .filter(
            pipeline=pipeline,
            run_type=AutoresearchRun.RunType.INFERENCE,
            status=AutoresearchRun.Status.RUNNING,
            # A run older than the workflow timeout lost its worker, so it must not block a new run.
            started_at__gte=django_timezone.now() - INFERENCE_WORKFLOW_TIMEOUT,
        )
        # A shadow model's run belongs to the champion's cadence, not to a scoring the caller can poll.
        .exclude(metrics__has_key="shadow")
        .order_by("-started_at")
        .first()
    )


def score_pipeline(team_id: int, pipeline_id: str | UUID, *, user: User, allow_action_target: bool = True) -> Run:
    """Start scoring the inference population with the champion model and return the running run.

    Scoring runs in ``AutoresearchInferenceWorkflow``, so the caller polls the returned run for its
    outcome. When an inference run for the pipeline is already running, this returns that run and
    starts nothing.

    ``allow_action_target=False`` refuses an action target with ``InvalidTarget``: a recipe-only
    champion relabels on the action's steps, and a target-relative population selects on them.
    The target is frozen once a model exists, so this read needs no lock.
    """
    # The scoring module imports pandas and pyarrow.
    from ..inference.scoring import ScoringWindow, create_inference_run  # noqa: PLC0415

    pipeline = _pipeline_row(team_id, pipeline_id, live_only=True)
    if pipeline.status == AutoresearchPipeline.Status.PAUSED:
        raise AutoresearchConflict("The pipeline is paused. Resume it before scoring.")
    if not allow_action_target and pipeline.target_definition.get("type") == "action":
        raise InvalidTarget("An action target needs the action:read scope.")
    _require_resolvable_target(pipeline)
    champion = (
        AutoresearchModel.objects.for_team(team_id)
        .filter(pipeline=pipeline, role=AutoresearchModel.Role.CHAMPION)
        .order_by("-created_at")
        .first()
    )
    if not champion:
        raise AutoresearchConflict("No champion model found. Run training first.")

    window = ScoringWindow.for_date()
    with transaction.atomic():
        # The row lock makes a second click wait for the first one's run row, then return it.
        AutoresearchPipeline.objects.for_team(team_id).select_for_update().get(pk=pipeline.pk)
        running = _running_inference_run(team_id, pipeline)
        if running:
            return _run_to_contract(running)
        run = create_inference_run(pipeline=pipeline, model=champion, window=window)

    try:
        _start_inference_workflow(
            team_id=team_id,
            pipeline_id=str(pipeline.pk),
            prediction_date=window.prediction_date.isoformat(),
            run_id=str(run.pk),
            user_id=user.pk,
        )
    except _InferenceAlreadyStarted:
        # The daily sweep scores this date now, but its activity has not created its row yet.
        run.delete()
        running = _running_inference_run(team_id, pipeline)
        if running:
            return _run_to_contract(running)
        raise AutoresearchConflict("Scoring is already running for this model. Try again in a few minutes.")
    except Exception as exc:
        run.status = AutoresearchRun.Status.FAILED
        run.error = f"Could not start scoring: {exc}"[:2000]
        run.completed_at = django_timezone.now()
        run.save(update_fields=["status", "error", "completed_at"])
        raise
    return _run_to_contract(run)


def _start_inference_workflow(
    *, team_id: int, pipeline_id: str, prediction_date: str, run_id: str, user_id: int
) -> None:
    # The Temporal client and the workflow module load only when a manual run starts.
    from temporalio.common import WorkflowIDReusePolicy  # noqa: PLC0415
    from temporalio.exceptions import WorkflowAlreadyStartedError  # noqa: PLC0415

    from posthog.temporal.common.client import sync_connect  # noqa: PLC0415

    from ..temporal.workflows import (  # noqa: PLC0415
        AutoresearchInferenceWorkflow,
        InferenceWorkflowInput,
        inference_workflow_id,
    )

    client = sync_connect()
    try:
        asyncio.run(
            client.start_workflow(
                AutoresearchInferenceWorkflow.run,
                InferenceWorkflowInput(
                    pipeline_id=pipeline_id,
                    team_id=team_id,
                    prediction_date=prediction_date,
                    run_id=run_id,
                    user_id=user_id,
                ),
                id=inference_workflow_id(pipeline_id, prediction_date),
                task_queue=settings.AUTORESEARCH_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                execution_timeout=INFERENCE_WORKFLOW_TIMEOUT,
            )
        )
    except WorkflowAlreadyStartedError as exc:
        raise _InferenceAlreadyStarted() from exc


def validate_pipeline_online(
    team_id: int, pipeline_id: str | UUID, *, user: User, allow_action_target: bool = True
) -> list[Run]:
    """Score matured prediction dates against realized outcomes.

    ``allow_action_target=False`` refuses an action target with ``InvalidTarget``, because the
    realized labels come from the action's steps. The target is frozen once a model exists, so
    this read needs no lock.
    """
    # Online validation loads the inference sandbox, which imports pandas and pyarrow.
    from ..evaluation.online_validation import run_online_validation_for_pipeline  # noqa: PLC0415

    pipeline = _pipeline_row(team_id, pipeline_id, live_only=True)
    if not allow_action_target and pipeline.target_definition.get("type") == "action":
        raise InvalidTarget("An action target needs the action:read scope.")
    _require_resolvable_target(pipeline)
    try:
        runs = run_online_validation_for_pipeline(pipeline=pipeline, user=user)
    except ActionNotFound:
        raise AutoresearchConflict("The pipeline's target action no longer exists.")
    return [_run_to_contract(run) for run in runs]


def online_performance(
    team_id: int, pipeline_id: str | UUID, *, limit: int = ONLINE_PERFORMANCE_DATES_DEFAULT
) -> OnlinePerformance:
    """Realized metrics per model per validated prediction date, newest date first.

    Reads the completed validation runs, not the model rows: a model row keeps only its newest
    date, and promotion archives the former champion, but each run keeps every model it scored.
    ``limit`` bounds the number of (prediction date, horizon) groups. When a group was validated
    more than once, its newest completed run holds the current evidence.
    """
    pipeline = _pipeline_row(team_id, pipeline_id)
    limit = max(1, min(limit, ONLINE_PERFORMANCE_DATES_MAX))
    runs = latest_validation_runs(team_id, pipeline, limit=limit)
    model_ids = {model_id for run in runs for model_id in (run.metrics.get("per_model") or {})}
    current_roles = dict(
        AutoresearchModel.objects.for_team(team_id)
        .filter(pipeline=pipeline, pk__in=[_as_uuid(model_id) for model_id in model_ids])
        .values_list("id", "role")
    )
    rows: list[OnlinePerformanceRow] = []
    for run in runs:
        prediction_date = date.fromisoformat(run.metrics["prediction_date"])
        for model_id, m in sorted((run.metrics.get("per_model") or {}).items()):
            model_uuid = UUID(model_id)
            bins = m.get("calibration_bins")
            confusion = m.get("confusion")
            rows.append(
                OnlinePerformanceRow(
                    validation_run_id=run.id,
                    prediction_date=prediction_date,
                    horizon_days=int(run.metrics.get("horizon_days") or pipeline.horizon_days),
                    weekday=prediction_date.isoweekday(),
                    model_id=model_uuid,
                    emitted_role=m.get("emitted_role") or "",
                    current_role=current_roles.get(model_uuid, "deleted"),
                    n_scored=int(m.get("n_scored") or 0),
                    n_positive=int(m.get("n_positive") or 0),
                    base_rate=float(m.get("base_rate") or 0.0),
                    mean_p_y=m.get("mean_p_y"),
                    realized_auc=m.get("realized_auc"),
                    realized_auc_ci_low=m.get("realized_auc_ci_low"),
                    realized_auc_ci_high=m.get("realized_auc_ci_high"),
                    brier_score=m.get("brier_score"),
                    calibration_error=m.get("calibration_error"),
                    lift_at_10=m.get("lift_at_10"),
                    lift_at_20=m.get("lift_at_20"),
                    average_precision=m.get("average_precision"),
                    confusion=ConfusionByCutoff(
                        **{cutoff: ConfusionCounts(**counts) for cutoff, counts in confusion.items()}
                    )
                    if confusion is not None
                    else None,
                    # Dates checked before the cut point was stored used the fixed one.
                    likely_threshold=m.get("likely_threshold", FIXED_LIKELY_THRESHOLD)
                    if confusion is not None
                    else None,
                    calibration_bins=[CalibrationBin(**b) for b in bins] if bins is not None else None,
                    warning=m.get("warning"),
                    validated_at=run.completed_at,
                )
            )
    return OnlinePerformance(rows=rows, segment_thresholds=_segment_thresholds(team_id, pipeline))


def _segment_thresholds(team_id: int, pipeline: AutoresearchPipeline) -> PredictionSegmentThresholds:
    """The current cut points, from a fixed window of checked dates so the request's ``limit`` cannot move them."""
    runs = latest_validation_runs(team_id, pipeline, limit=BASE_RATE_DATES)
    champion = (
        AutoresearchModel.objects.for_team(team_id)
        .filter(pipeline=pipeline, role=AutoresearchModel.Role.CHAMPION)
        .values("id", "metrics")
        .first()
    )
    thresholds = segment_thresholds(runs, training_rate=training_base_rate(champion["metrics"]) if champion else None)
    calibration = champion_score_calibration(runs, str(champion["id"])) if champion is not None else None
    return PredictionSegmentThresholds(
        likely_threshold=thresholds.likely,
        possible_threshold=thresholds.possible,
        likely_lift=LIKELY_LIFT,
        base_rate=thresholds.base_rate,
        base_rate_dates=thresholds.dates,
        base_rate_source=thresholds.source,
        champion_mean_p_y=calibration.mean_p_y if calibration else None,
        champion_base_rate=calibration.base_rate if calibration else None,
        scores_miscalibrated=calibration.miscalibrated if calibration else False,
    )


# ── Training runs ──────────────────────────────────────────────────────────


def list_training_runs(team_id: int, *, pipeline_id: str | UUID | None, page: PageRequest) -> Page[TrainingRun]:
    qs = AutoresearchTrainingRun.objects.for_team(team_id).prefetch_related("iterations").order_by("-created_at")
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    return select_page(qs, page).map(_training_run_to_contract)


def get_training_run(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None
) -> TrainingRun | None:
    try:
        return _training_run_to_contract(_training_run_row(team_id, training_run_id, pipeline_id=pipeline_id))
    except TrainingRunNotFound:
        return None


def _claim_pipeline_for_training(team_id: int, pipeline_id: str | UUID) -> AutoresearchPipeline:
    """Lock a live pipeline that has no running training run. Call inside ``transaction.atomic()``.

    Every path that opens a run takes this lock, so two starts cannot both see no live run.
    """
    pipeline_uuid = _as_uuid(pipeline_id)
    if pipeline_uuid is None:
        raise PipelineNotFound("Pipeline not found.")
    try:
        pipeline = (
            AutoresearchPipeline.objects.for_team(team_id)
            .exclude(status=AutoresearchPipeline.Status.ARCHIVED)
            .select_for_update()
            .get(pk=pipeline_uuid)
        )
    except AutoresearchPipeline.DoesNotExist:
        raise PipelineNotFound("Pipeline not found.")
    if pipeline.status == AutoresearchPipeline.Status.PAUSED:
        raise AutoresearchConflict("The pipeline is paused. Resume it before training.")
    if _has_live_training_run(team_id, pipeline):
        raise AutoresearchConflict(
            "A training run is already in progress for this pipeline. "
            "Wait for it to finish, or check its status in the training runs list."
        )
    return pipeline


def start_training(
    team_id: int,
    pipeline_id: str | UUID,
    *,
    iteration_budget: int | None,
    user_id: int,
    allow_action_target: bool = True,
) -> TrainingRun:
    """Start an asynchronous training run in a sandbox.

    Mirrors the scheduled coordinator's kickoff guard: the pipeline row is locked so a
    concurrent manual and scheduled start serialize, and a second live run is refused.
    ``run_training`` stays inside the lock so the new run row commits before a waiting
    request re-checks.

    ``allow_action_target=False`` refuses an action target with ``InvalidTarget``. The check
    reads the locked row, so a concurrent edit of the target cannot slip past it.

    Raises ``TrainingRunCapReached`` when the project has used its daily limit of sandbox training
    runs, across all its pipelines, ``TrainingBudgetReached`` when it has used its monthly training
    budget, and ``LivePipelineCapReached`` when a draft's first run would take the project over its
    live pipeline limit.
    """
    # The runner and the sandbox import pandas and pyarrow, so the router path loads them only here.
    from ..inference.sandbox import SandboxInferenceError  # noqa: PLC0415
    from ..training.runner import run_training  # noqa: PLC0415
    from ..training.stale import fail_stale_training_runs  # noqa: PLC0415

    # A run whose sandbox died would otherwise refuse this start for good.
    if (pipeline_uuid := _as_uuid(pipeline_id)) is not None:
        fail_stale_training_runs(team_id=team_id, pipeline_id=pipeline_uuid)
    # The flag read can call out, so it runs before the row lock is taken.
    limits = limits_for_team(team_id)
    with transaction.atomic():
        pipeline = _claim_pipeline_for_training(team_id, pipeline_id)
        if not allow_action_target and pipeline.target_definition.get("type") == "action":
            raise InvalidTarget("An action target needs the action:read scope.")
        # The run moves a draft to bootstrapping, which is live.
        if pipeline.status == AutoresearchPipeline.Status.DRAFT:
            _require_live_pipeline_slot(team_id, limits)
        if cap := check_training_run_cap(team_id, limits):
            raise TrainingRunCapReached(used=cap.used, limit=cap.limit, next_slot_at=cap.next_slot_at)
        if spent := check_training_budget(team_id, limits):
            raise TrainingBudgetReached(spent_usd=spent.spent_usd, limit_usd=spent.limit_usd, resets_at=spent.resets_at)
        budget = iteration_budget or pipeline.iterations_per_run
        try:
            training_run = run_training(
                pipeline=pipeline,
                iteration_budget=budget,
                user_id=user_id,
                kickoff_reason=AutoresearchTrainingRun.KickoffReason.MANUAL,
                limits=limits,
            )
        except ActionNotFound:
            raise AutoresearchConflict("The pipeline's target action no longer exists.")
        except (ValueError, SandboxInferenceError) as exc:
            # run_training refuses an unresolvable target or a departed creator before any write.
            raise AutoresearchConflict(str(exc)) from exc
    return _training_run_to_contract(training_run)


def open_training_run(
    team_id: int, pipeline_id: str | UUID, *, iteration_budget: int | None, allow_action_target: bool = True
) -> TrainingRun:
    """Open a run an external agent will record iterations against.

    ``allow_action_target`` works as in ``start_training``: materializing features on the run
    labels on the action's steps, so the scope check reads the locked row.

    A draft goes live when this run promotes its first champion, so opening one on a draft checks
    the project's live pipeline limit, and ``LivePipelineCapReached`` refuses it at the limit.
    """
    pipeline = _pipeline_row(team_id, pipeline_id)
    if pipeline.status == AutoresearchPipeline.Status.ARCHIVED:
        raise AutoresearchConflict("Cannot open a training run on an archived pipeline.")
    # The flag read can call out, so it runs before the row lock is taken.
    limits = limits_for_team(team_id) if pipeline.status == AutoresearchPipeline.Status.DRAFT else None
    with transaction.atomic():
        pipeline = _claim_pipeline_for_training(team_id, pipeline.pk)
        if not allow_action_target and pipeline.target_definition.get("type") == "action":
            raise InvalidTarget("An action target needs the action:read scope.")
        if limits is not None and pipeline.status == AutoresearchPipeline.Status.DRAFT:
            _require_live_pipeline_slot(team_id, limits)
        row = AutoresearchTrainingRun.objects.create(
            pipeline=pipeline,
            status=AutoresearchTrainingRun.Status.RUNNING,
            kickoff_reason=AutoresearchTrainingRun.KickoffReason.MANUAL,
            iteration_budget=iteration_budget or pipeline.iterations_per_run,
            started_at=django_timezone.now(),
        )
    return _training_run_to_contract(row)


def record_iteration(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None, fields: dict[str, Any]
) -> Iteration:
    """Record one iteration of an open run. Idempotent on ``iteration_number``."""
    recipe_snapshot = fields["recipe_snapshot"]
    model_spec = fields["model_spec"]
    recipe_hash = hashlib.sha256(
        json.dumps({"recipe": recipe_snapshot, "spec": model_spec}, sort_keys=True).encode()
    ).hexdigest()
    iteration_number = fields["iteration_number"]

    # Completion locks the run row and freezes it. Recording takes the same lock so the status
    # check and the upsert see one state: an iteration can no longer land on a run that
    # completed in between and go missing from its champion selection and summary.
    with transaction.atomic():
        training_run = _training_run_row(
            team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False, for_update=True
        )
        if training_run.status != AutoresearchTrainingRun.Status.RUNNING:
            raise AutoresearchConflict("Can only record iterations on a running training run.")

        recorded = AutoresearchIteration.objects.filter(training_run=training_run)
        is_new_number = not recorded.filter(iteration_number=iteration_number).exists()
        if is_new_number and recorded.count() >= training_run.iteration_budget:
            raise AutoresearchConflict(
                f"Training run has used its iteration budget of {training_run.iteration_budget}. "
                "Re-sending a recorded iteration_number still updates that iteration."
            )

        defaults: dict[str, Any] = {
            "pipeline": training_run.pipeline,
            "recipe_hash": recipe_hash,
            "recipe_snapshot": recipe_snapshot,
            "model_spec": model_spec,
            "train_score": fields.get("train_score"),
            "holdout_score": fields.get("holdout_score"),
            "status": fields["status"],
            "agent_description": fields.get("agent_description", ""),
            "summary": fields.get("summary") or None,
            "headline": fields.get("headline") or None,
            "agent_confidence": fields.get("agent_confidence"),
        }
        # A re-send that omits parent_suggestion keeps the attribution it recorded the first
        # time; only an explicit null clears it.
        parent_suggestion = None
        if "parent_suggestion" in fields:
            parent_suggestion = _parent_suggestion_row(team_id, training_run, fields["parent_suggestion"])
            defaults["parent_suggestion"] = parent_suggestion
        if "baseline_of_model" in fields:
            defaults["baseline_of_model"] = _baseline_champion_row(
                team_id, training_run, fields["baseline_of_model"], iteration_number=iteration_number
            )

        iteration, _ = AutoresearchIteration.objects.update_or_create(
            team_id=team_id,
            training_run=training_run,
            iteration_number=iteration_number,
            defaults=defaults,
        )

        # Spawning an iteration from a suggestion is itself acting on it, so the suggestion
        # advances even if the agent never calls the respond endpoint.
        if parent_suggestion and parent_suggestion.status in (
            AutoresearchSuggestion.Status.QUEUED,
            AutoresearchSuggestion.Status.PICKED_UP,
        ):
            parent_suggestion.status = AutoresearchSuggestion.Status.ACTED_ON
            parent_suggestion.save(update_fields=["status", "updated_at"])

    return _iteration_to_contract(iteration)


def _parent_suggestion_row(
    team_id: int, training_run: AutoresearchTrainingRun, suggestion_id: Any
) -> AutoresearchSuggestion | None:
    """The suggestion an iteration acts on, scoped to the run's pipeline so a foreign id cannot attach."""
    if not suggestion_id:
        return None
    suggestion_uuid = _as_uuid(suggestion_id)
    suggestion = None
    if suggestion_uuid is not None:
        suggestion = (
            AutoresearchSuggestion.objects.for_team(team_id)
            .filter(id=suggestion_uuid, pipeline=training_run.pipeline)
            .first()
        )
    if suggestion is None:
        raise AutoresearchConflict("parent_suggestion not found on this pipeline.")
    if suggestion.status == AutoresearchSuggestion.Status.DISMISSED:
        raise AutoresearchConflict("parent_suggestion was dismissed, so an iteration cannot act on it.")
    return suggestion


def _baseline_champion_row(
    team_id: int, training_run: AutoresearchTrainingRun, model_id: Any, *, iteration_number: int
) -> AutoresearchModel | None:
    """The champion an iteration refits as the run's baseline. Promotion compares candidates with
    the baseline's score, so only the current champion qualifies, and only once per run."""
    if not model_id:
        return None
    model_uuid = _as_uuid(model_id)
    champion = None
    if model_uuid is not None:
        champion = (
            AutoresearchModel.objects.for_team(team_id)
            .filter(id=model_uuid, pipeline=training_run.pipeline, role=AutoresearchModel.Role.CHAMPION)
            .first()
        )
    if champion is None:
        raise AutoresearchConflict("baseline_of_model must be the current champion of this pipeline.")
    other_baseline = (
        AutoresearchIteration.objects.filter(training_run=training_run, baseline_of_model__isnull=False)
        .exclude(iteration_number=iteration_number)
        .first()
    )
    if other_baseline is not None:
        raise AutoresearchConflict(
            f"Iteration {other_baseline.iteration_number} is already this run's baseline. A run has one baseline."
        )
    return champion


def complete_run(
    team_id: int,
    training_run_id: str | UUID,
    *,
    pipeline_id: str | UUID | None = None,
    best_iteration_id: Any = None,
    model_explanation: dict[str, Any] | None = None,
    recommended_next: str = "",
    distillation: str = "",
    report_notebook_short_id: str = "",
    reader_summary: str | None = None,
    headline: str | None = None,
    next_steps: list[str] | None = None,
    verdict: str | None = None,
    verdict_reason: str | None = None,
    verdict_next_run_in_days: int | None = None,
) -> TrainingRun:
    """Finalize a run. Promotion is server-side, so an agent cannot set the champion."""
    # Promotion imports the inference sandbox, and with it pandas and pyarrow; the router imports
    # this facade on the first request, so the heavy chain loads only when a run completes.
    from ..training.promotion import PromotionError, complete_training_run  # noqa: PLC0415

    training_run = _training_run_row(team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False)
    if training_run.status not in (
        AutoresearchTrainingRun.Status.RUNNING,
        AutoresearchTrainingRun.Status.PENDING,
    ):
        raise AutoresearchConflict("Training run is already completed or failed.")
    try:
        complete_training_run(
            training_run,
            best_iteration_id=best_iteration_id,
            model_explanation=model_explanation or {},
            recommended_next=recommended_next or "",
            distillation=distillation or "",
            report_notebook_short_id=report_notebook_short_id or "",
            reader_summary=reader_summary or None,
            headline=headline or None,
            next_steps=next_steps or None,
            verdict=verdict or None,
            verdict_reason=verdict_reason or None,
            verdict_next_run_in_days=verdict_next_run_in_days,
        )
    except PromotionError as exc:
        raise AutoresearchConflict(str(exc)) from exc
    training_run.refresh_from_db()
    if training_run.status != AutoresearchTrainingRun.Status.COMPLETED:
        # The TaskRun failure handler won the race for the row lock, so promotion answered with
        # its no-op and the run is failed, not completed.
        raise AutoresearchConflict("Training run failed before it could be completed.")
    return _training_run_to_contract(training_run)


def stop_training_run(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None, user_id: int | None = None
) -> TrainingRun:
    """Stop an open run: fail it so nothing is promoted, then cancel its sandbox.

    A pipeline whose first run this was goes back to draft, so its definition can change again.
    Raises ``AutoresearchConflict`` when the run already finished.
    """
    # The stop path imports the ingestion safety net, and with it pandas and pyarrow.
    from ..training.stop import stop_training_run as stop_run  # noqa: PLC0415

    training_run = _training_run_row(team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False)
    if not stop_run(training_run, user_id=user_id):
        raise AutoresearchConflict("The training run already finished.")
    return _training_run_to_contract(_training_run_row(team_id, training_run.pk))


def training_run_history(team_id: int, pipeline_id: str | UUID, *, limit: int = 5) -> TrainingRunHistory:
    """Prior completed runs a new run reads to orient.

    This pipeline's own history first, backfilled with same-target sibling pipelines on the
    team, so a fresh pipeline still inherits what the team already learned about the target.
    """
    pipeline = _pipeline_row(team_id, pipeline_id)
    limit = max(1, min(limit, HISTORY_LIMIT_MAX))

    completed = (
        AutoresearchTrainingRun.objects.for_team(team_id)
        .filter(status=AutoresearchTrainingRun.Status.COMPLETED)
        .select_related("pipeline")
        .prefetch_related("iterations")
    )
    # Postgres puts NULLs first on a bare DESC, so an undated completed run would outrank every
    # dated one; the id breaks ties so a page is the same on every read.
    newest_first = (F("completed_at").desc(nulls_last=True), "-id")
    runs = list(completed.filter(pipeline=pipeline).order_by(*newest_first)[:limit])
    remaining = limit - len(runs)
    if remaining > 0:
        runs += list(
            completed.filter(_same_target_as(pipeline)).exclude(pipeline=pipeline).order_by(*newest_first)[:remaining]
        )

    return TrainingRunHistory(
        runs=[
            TrainingRunHistoryEntry(
                run_id=run.id,
                pipeline_id=run.pipeline_id,
                is_current_pipeline=run.pipeline_id == pipeline.id,
                target_event=run.pipeline.target_event,
                horizon_days=run.pipeline.horizon_days,
                best_holdout_score=run.best_holdout_score,
                iteration_count=run.iteration_count,
                completed_at=run.completed_at,
                summary=run.summary or None,
                verdict=run.verdict,
                verdict_reason=run.verdict_reason,
                verdict_next_run_in_days=run.verdict_next_run_in_days,
                iterations=[_iteration_trail_entry(i) for i in run.iterations.all()],
            )
            for run in runs
        ]
    )


def _same_target_as(pipeline: AutoresearchPipeline) -> Q:
    """Sibling pipelines that predict the same outcome, not merely the same display name.

    An action and an event can share a name, so an action target matches on its id, and an
    event target also accepts the empty definition creation stored before it was normalized.
    """
    definition = pipeline.target_definition or {}
    if definition.get("type") == "action":
        return Q(
            pipeline__target_definition__type="action",
            pipeline__target_definition__action_id=definition.get("action_id"),
        )
    return Q(pipeline__target_event=pipeline.target_event) & (
        Q(pipeline__target_definition__type="event") | ~Q(pipeline__target_definition__has_key="type")
    )


# ── Feature materialization ────────────────────────────────────────────────


def materialize_features(
    team_id: int,
    training_run_id: str | UUID,
    *,
    pipeline_id: str | UUID | None = None,
    features_sql: str,
    user: User,
) -> MaterializedFeatures:
    """Run ``features_sql`` server-side and write the parquet into this run's sandbox.

    The rows never pass through the agent's context and there is no row cap. The destination
    paths are fixed by the framework — the agent supplies the query, never where it lands.
    """
    # The inference sandbox imports pandas and pyarrow; the router imports this module for
    # every web worker, so the heavy path loads only when a run materializes.
    from ..inference.sandbox import SandboxInferenceError, label_classes, materialize_training_data  # noqa: PLC0415

    training_run = _training_run_row(team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False)
    if training_run.status != AutoresearchTrainingRun.Status.RUNNING:
        raise AutoresearchConflict("Can only materialize features for a running training run.")
    validate_features_sql(features_sql)

    sandbox_id = _resolve_run_sandbox_id(training_run)
    team = Team.objects.get(pk=team_id)
    try:
        data, cost = measure_queries(
            lambda: materialize_training_data(
                team=team,
                pipeline=training_run.pipeline,
                feature_sql=features_sql,
                user=user,
                anchor_ts=training_run.anchor_ts,
            )
        )
    except (SandboxInferenceError, RecipeValidationError) as exc:
        raise AutoresearchConflict(f"Feature materialization failed: {exc}") from exc
    if not data.train_rows:
        raise AutoresearchConflict("features_sql produced no training rows.")
    if not data.feature_cols:
        raise AutoresearchConflict("features_sql produced no numeric feature columns.")
    # The folds are fixed per person, so another features_sql cannot repair a split that cannot
    # be fitted or scored. Refusing here tells the agent the population is too thin instead of
    # letting it spend the run on iterations completion can never score.
    if not data.holdout_rows:
        raise AutoresearchConflict("The population is too small to hold out an evaluation set. Widen the population.")
    if len(label_classes(data.train_rows)) < 2:
        raise AutoresearchConflict(
            "The training set has only one label class, so no model can be fitted. Widen the population."
        )
    if len(label_classes(data.holdout_rows)) < 2:
        raise AutoresearchConflict(
            "The holdout set has only one label class, so no holdout AUC can be computed. Widen the population."
        )

    paths = _write_feature_parquets(sandbox_id, data)
    return MaterializedFeatures(
        train_features_path=paths["train_features_path"],
        train_labels_path=paths["train_labels_path"],
        holdout_features_path=paths["holdout_features_path"],
        holdout_labels_path=paths["holdout_labels_path"],
        n_train=len(data.train_rows),
        n_holdout=len(data.holdout_rows),
        n_features=len(data.feature_cols),
        feature_cols=list(data.feature_cols),
        elapsed_s=cost.elapsed_s,
        rows_read=cost.rows_read,
        hints=feature_sql_hints(features_sql),
    )


def _resolve_run_sandbox_id(training_run: AutoresearchTrainingRun) -> str:
    """Resolve the live sandbox for this run from its TaskRun state.

    The sandbox id comes from the team-scoped run record, never from the client, and is
    verified to belong to this training run.
    """
    from products.tasks.backend.facade import api as tasks_facade  # noqa: PLC0415

    if not training_run.task_run_id:
        raise AutoresearchConflict("This training run has no sandbox (e.g. a stub run). Cannot materialize features.")
    task_run = tasks_facade.get_task_run(training_run.task_run_id)
    if task_run is None:
        raise AutoresearchConflict("Sandbox task run not found for this training run.")
    state = task_run.state if isinstance(task_run.state, dict) else {}
    if str(state.get("autoresearch_training_run_id")) != str(training_run.id):
        raise AutoresearchConflict("Sandbox does not belong to this training run.")
    sandbox_id = state.get("sandbox_id")
    if not sandbox_id:
        raise AutoresearchConflict("Sandbox is not ready yet — try again once the agent has started.")
    return str(sandbox_id)


def _write_feature_parquets(sandbox_id: str, data: Any) -> dict[str, str]:
    """Serialize the train/holdout matrices to parquet and write them into the agent's sandbox."""
    # Same reason as in materialize_features: the sandbox providers and pandas stay off the
    # router's import path.
    from products.tasks.backend.facade.sandbox import (  # noqa: PLC0415
        SandboxExecutionError,
        SandboxNotFoundError,
        SandboxNotRunningError,
        SandboxTimeoutError,
        get_sandbox_class_for_sandbox_id,
    )

    from ..inference.sandbox import SandboxInferenceError, features_parquet, labels_parquet  # noqa: PLC0415

    try:
        sandbox = get_sandbox_class_for_sandbox_id(sandbox_id).get_by_id(sandbox_id)
    except Exception as exc:
        raise AutoresearchConflict(f"Could not connect to the run's sandbox: {exc}") from exc
    try:
        files = {
            "train_features_path": ("train_features.parquet", features_parquet(data.train_rows, data.feature_cols)),
            "train_labels_path": ("train_labels.parquet", labels_parquet(data.train_rows)),
            "holdout_features_path": (
                "holdout_features.parquet",
                features_parquet(data.holdout_rows, data.feature_cols),
            ),
            "holdout_labels_path": ("holdout_labels.parquet", labels_parquet(data.holdout_rows)),
        }
    except SandboxInferenceError as exc:
        raise AutoresearchConflict(f"Feature materialization failed: {exc}") from exc
    # Each request gets its own directory, so two overlapping materializations cannot read each
    # other's files, and a request that fails part-way leaves nothing at a path it returned.
    directory = f"{_AGENT_FEATURE_DIR}/{uuid4().hex}"
    paths: dict[str, str] = {}
    for key, (name, content) in files.items():
        path = f"{directory}/{name}"
        try:
            result = sandbox.write_file(path, content)
        except (SandboxNotRunningError, SandboxExecutionError, SandboxNotFoundError, SandboxTimeoutError) as exc:
            raise AutoresearchConflict(f"Failed to write {path} into the sandbox: {exc}") from exc
        if result.exit_code != 0:
            raise AutoresearchConflict(f"Failed to write {path} into the sandbox: {result.stderr[:300]}")
        paths[key] = path
    return paths


# ── Artifact bundle ────────────────────────────────────────────────────────


def _bundle_prefix(team_id: int, training_run: AutoresearchTrainingRun) -> str:
    return artifact_store.bundle_prefix(
        team_id=team_id,
        pipeline_id=str(training_run.pipeline_id),
        training_run_id=str(training_run.id),
    )


def list_artifacts(team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None) -> ArtifactList:
    training_run = _training_run_row(team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False)
    paths = artifact_store.list_artifacts(_bundle_prefix(team_id, training_run))
    return ArtifactList(paths=paths, count=len(paths))


def write_artifact(
    team_id: int,
    training_run_id: str | UUID,
    *,
    pipeline_id: str | UUID | None = None,
    path: str,
    content_base64: str,
) -> StoredArtifact:
    """Store one file of the run's bundle. The bundle freezes once the run leaves ``running``."""
    try:
        content = base64.b64decode(content_base64, validate=True)
    except Exception as exc:
        raise AutoresearchConflict("content_base64 is not valid base64.") from exc
    try:
        rel = artifact_store.normalize_artifact_path(path)
    except artifact_store.InvalidArtifact as exc:
        raise InvalidArtifactPath(str(exc)) from exc
    if rel == artifact_store.MODEL_PKL:
        # The fitted model is written by the framework after completion. An agent-written model.pkl
        # would make scoring skip its self-healing fit and serve those bytes on every cadence.
        raise InvalidArtifactPath(f"{artifact_store.MODEL_PKL} is written by the framework and cannot be uploaded.")
    if rel == artifact_store.FEATURES_SQL:
        _require_runnable_features_sql(content)
    # Completion validates and freezes the bundle under the run row lock. Writing under the same
    # lock means an upload that started while the run was RUNNING cannot land after completion
    # read the bundle.
    with transaction.atomic():
        training_run = _running_run_for_write(team_id, training_run_id, pipeline_id=pipeline_id)
        prefix = _bundle_prefix(team_id, training_run)
        existing = artifact_store.list_artifacts(prefix)
        if rel not in existing and len(existing) >= MAX_BUNDLE_FILES:
            raise AutoresearchConflict(
                f"This bundle already holds {MAX_BUNDLE_FILES} files. Delete a file before uploading another."
            )
        try:
            stored = artifact_store.write_artifact(prefix, rel, content)
        except artifact_store.InvalidArtifact as exc:
            raise InvalidArtifactPath(str(exc)) from exc
        except ObjectStorageError as exc:
            raise ArtifactStorageUnavailable(f"The artifact could not be stored: {exc}") from exc
    return StoredArtifact(path=stored.path, size_bytes=stored.size_bytes, sha256=stored.sha256)


def _require_runnable_features_sql(content: bytes) -> None:
    """Refuse feature SQL the fit would refuse, so a champion never lands without a model."""
    from ..inference.sandbox import SandboxInferenceError, validate_runnable_feature_sql  # noqa: PLC0415

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return  # the store refuses the bytes with its own message
    try:
        validate_runnable_feature_sql(text, source=artifact_store.FEATURES_SQL)
    except SandboxInferenceError as exc:
        raise InvalidArtifactPath(str(exc)) from exc


def _running_run_for_write(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None
) -> AutoresearchTrainingRun:
    training_run = _training_run_row(
        team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False, for_update=True
    )
    if training_run.status != AutoresearchTrainingRun.Status.RUNNING:
        raise AutoresearchConflict("The bundle is frozen because the training run is no longer running.")
    return training_run


def read_artifact(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None, path: str
) -> ArtifactContent:
    training_run = _training_run_row(team_id, training_run_id, pipeline_id=pipeline_id, with_iterations=False)
    prefix = _bundle_prefix(team_id, training_run)
    try:
        content = artifact_store.read_artifact(prefix, path)
    except artifact_store.InvalidArtifactPath as exc:
        raise InvalidArtifactPath(str(exc)) from exc
    except artifact_store.BundleNotFound as exc:
        raise ArtifactNotFound(str(exc)) from exc
    return ArtifactContent(
        path=artifact_store.normalize_artifact_path(path),
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        content_base64=base64.b64encode(content).decode("ascii"),
    )


def delete_artifact(
    team_id: int, training_run_id: str | UUID, *, pipeline_id: str | UUID | None = None, path: str
) -> ArtifactDeleteResult:
    try:
        normalized = artifact_store.normalize_artifact_path(path)
    except artifact_store.InvalidArtifactPath as exc:
        raise InvalidArtifactPath(str(exc)) from exc
    with transaction.atomic():
        training_run = _running_run_for_write(team_id, training_run_id, pipeline_id=pipeline_id)
        try:
            deleted = artifact_store.delete_artifact(_bundle_prefix(team_id, training_run), normalized)
        except ObjectStorageError as exc:
            raise ArtifactStorageUnavailable(f"The artifact could not be deleted: {exc}") from exc
    return ArtifactDeleteResult(path=normalized, deleted=deleted)


# ── Suggestions ────────────────────────────────────────────────────────────


def list_suggestions(team_id: int, *, pipeline_id: str | UUID | None, page: PageRequest) -> Page[Suggestion]:
    qs = _suggestion_rows(team_id, pipeline_id=pipeline_id).order_by("-created_at")
    return select_page(qs, page).map(_suggestion_to_contract)


def _suggestion_rows(team_id: int, *, pipeline_id: str | UUID | None) -> Any:
    """Suggestions in this team, and under ``pipeline_id`` when the route names one.

    The contract lists the linked iteration ids, so they are prefetched here instead of read
    once per row when a page is serialized.
    """
    qs = (
        AutoresearchSuggestion.objects.for_team(team_id)
        .select_related("pipeline", "created_by")
        .prefetch_related(
            Prefetch(
                "iterations",
                queryset=AutoresearchIteration.objects.for_team(team_id).only("id", "parent_suggestion_id"),
            )
        )
    )
    if pipeline_id:
        qs = qs.filter(pipeline_id=_as_uuid(pipeline_id))
    return qs


def get_suggestion(
    team_id: int, suggestion_id: str | UUID, *, pipeline_id: str | UUID | None = None
) -> Suggestion | None:
    suggestion_uuid = _as_uuid(suggestion_id)
    if suggestion_uuid is None:
        return None
    row = _suggestion_rows(team_id, pipeline_id=pipeline_id).filter(pk=suggestion_uuid).first()
    return _suggestion_to_contract(row) if row else None


def create_suggestion(
    team_id: int,
    pipeline_id: str | UUID,
    *,
    prompt: str,
    priority: str,
    created_by: Any,
    from_training_agent: bool = False,
) -> Suggestion:
    """Queue a suggestion for the next run. One the training agent writes is an agent suggestion, so
    it never counts as a person's request, which ends a pipeline's refresh mode."""
    pipeline = _pipeline_row(team_id, pipeline_id)
    if pipeline.status == AutoresearchPipeline.Status.ARCHIVED:
        raise AutoresearchConflict("Cannot submit suggestions to an archived pipeline.")
    row = AutoresearchSuggestion.objects.create(
        pipeline=pipeline,
        created_by=created_by,
        prompt=prompt,
        priority=priority,
        source=AutoresearchSuggestion.Source.AGENT if from_training_agent else AutoresearchSuggestion.Source.USER,
    )
    return _suggestion_to_contract(row)


def respond_to_suggestion(
    team_id: int,
    suggestion_id: str | UUID,
    *,
    status: str,
    agent_response: str | None = None,
    pipeline_id: str | UUID | None = None,
) -> Suggestion:
    """Record how the agent handled a suggestion.

    A suggestion only moves forward: queued, then picked up, then acted on or dismissed. A
    retried or delayed response therefore cannot undo the ``acted_on`` that recording an
    iteration set, and ``acted_on`` itself is refused until an iteration is linked, because
    that is what the status promises the reader. The same status again only updates the note.
    """
    suggestion_uuid = _as_uuid(suggestion_id)
    if suggestion_uuid is None:
        raise SuggestionNotFound("Suggestion not found.")
    with transaction.atomic():
        row = (
            _suggestion_rows(team_id, pipeline_id=pipeline_id)
            .select_for_update(of=("self",))
            .filter(pk=suggestion_uuid)
            .first()
        )
        if row is None:
            raise SuggestionNotFound("Suggestion not found.")
        if row.pipeline.status == AutoresearchPipeline.Status.ARCHIVED:
            raise AutoresearchConflict("This pipeline is archived, so its suggestions can no longer be answered.")
        if status != row.status and _SUGGESTION_RANK[status] <= _SUGGESTION_RANK[row.status]:
            raise AutoresearchConflict(f"A suggestion cannot move from '{row.status}' to '{status}'.")
        if status == AutoresearchSuggestion.Status.ACTED_ON and not row.iterations.all():
            raise AutoresearchConflict(
                "Record an iteration with parent_suggestion set before marking a suggestion acted_on."
            )
        note = row.agent_response if agent_response is None else agent_response
        if status == AutoresearchSuggestion.Status.DISMISSED and not note.strip():
            raise AutoresearchConflict("Explain why the suggestion was dismissed in agent_response.")
        row.status = status
        row.agent_response = note
        row.save(update_fields=["status", "agent_response", "updated_at"])
    return _suggestion_to_contract(row)


_SUGGESTION_RANK: dict[str, int] = {
    AutoresearchSuggestion.Status.QUEUED: 0,
    AutoresearchSuggestion.Status.PICKED_UP: 1,
    AutoresearchSuggestion.Status.ACTED_ON: 2,
    AutoresearchSuggestion.Status.DISMISSED: 2,
}


# ── Recipe validation surface for the presentation layer ───────────────────

# The semantic population kinds the labeler can compile. Presentation validates a submitted
# spec against this so an uncompilable population is refused at creation, not at query time.
POPULATION_KINDS = _POPULATION_KINDS

# The event this product emits. It is excluded from every labeler and validation scan, so it
# can never be a target.
PREDICTION_EVENT_NAME = _PREDICTION_EVENT_NAME


def validate_iteration_recipe(*, model_spec: dict[str, Any], recipe_snapshot: dict[str, Any]) -> None:
    """Raise ``AutoresearchConflict`` if an agent-submitted recipe is outside the allowlist."""
    try:
        validate_recipe(model_spec=model_spec, recipe_snapshot=recipe_snapshot)
    except RecipeValidationError as exc:
        raise AutoresearchConflict(str(exc)) from exc


# ── Choice vocabularies for the presentation layer ─────────────────────────

# The (value, label) pairs behind each status-like field. Presentation declares its
# ChoiceFields from these so the generated enum components keep the names and labels the
# model-bound serializers produced — including the one shared with another product, which
# `ENUM_NAME_OVERRIDES` pins by value set.
PIPELINE_STATUS_CHOICES = AutoresearchPipeline.Status.choices
TEMPLATE_KEY_CHOICES = _TemplateKey.choices
# A plain list, not choices: the serializer explains why `code` is not an enum.
VALIDATION_WARNING_CODES = [code.value for code in _ValidationWarningCode]
VALIDATION_ERROR_CODE_CHOICES = _AutoresearchValidationErrorCode.choices
MODEL_ROLE_CHOICES = AutoresearchModel.Role.choices
TRAINING_RUN_STATUS_CHOICES = AutoresearchTrainingRun.Status.choices
KICKOFF_REASON_CHOICES = AutoresearchTrainingRun.KickoffReason.choices
TRAINING_RUN_VERDICT_CHOICES = AutoresearchTrainingRun.Verdict.choices
RESEARCH_INTERVAL_DAYS_CHOICES = list(_RESEARCH_INTERVAL_DAYS_CHOICES)
TRAINING_PHASE_CHOICES = [("explore", "Explore"), ("maintain", "Maintain")]
RESEARCH_MODE_CHOICES = AutoresearchPipeline.ResearchMode.choices
RESEARCH_MODE_SOURCE_CHOICES = AutoresearchPipeline.ResearchModeSource.choices
# Only a verdict backed by the backend's evidence sets this mode, so a person cannot.
RESEARCH_MODE_NOT_SETTABLE_BY_PERSON = AutoresearchPipeline.ResearchMode.WAITING_FOR_OUTCOMES
ITERATION_STATUS_CHOICES = AutoresearchIteration.Status.choices
SUGGESTION_PRIORITY_CHOICES = AutoresearchSuggestion.Priority.choices
SUGGESTION_STATUS_CHOICES = AutoresearchSuggestion.Status.choices
SUGGESTION_SOURCE_CHOICES = AutoresearchSuggestion.Source.choices
RUN_TYPE_CHOICES = AutoresearchRun.RunType.choices
BASE_RATE_SOURCE_CHOICES = BaseRateSource.choices
LIMIT_SOURCE_CHOICES = LimitSource.choices
RUN_STATUS_CHOICES = AutoresearchRun.Status.choices
FEATURE_DIRECTION_CHOICES = _FeatureDirection.choices
MAX_TOP_FEATURES = _MAX_TOP_FEATURES
