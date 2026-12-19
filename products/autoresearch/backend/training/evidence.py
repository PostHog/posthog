"""What the backend knows about a pipeline's research when a training run completes.

The training agent's verdict is advice from an untrusted author. Before the backend acts on
one, it needs its own facts, so completion computes them from rows the backend wrote: the
run history, the promotion reasons of its models, and the validation history. The only
agent-recorded value it depends on is which iteration was kept and scored, through the
promotion that selection decided.

The record goes into the run summary under ``research_evidence``, and ``research_mode.py`` checks
a verdict against it before it applies the verdict to the pipeline.
"""

from datetime import date
from typing import Any

from django.db.models import Max

from posthog.dataclasses import frozen

from products.autoresearch.backend.evaluation.history import latest_validation_runs
from products.autoresearch.backend.evaluation.maturity import matures_at
from products.autoresearch.backend.models import AutoresearchModel, AutoresearchRun, AutoresearchTrainingRun
from products.autoresearch.backend.training.schedule import schedule_runs_for, trailing_failed_research_runs

SUMMARY_KEY = "research_evidence"

# Validated groups read for the champion, so champion_validated_dates counts at most this many dates.
EVIDENCE_VALIDATION_GROUPS = 60


@frozen
class ResearchEvidence:
    # Completed research runs since the last run that promoted a model that beat the champion,
    # this run included. A refresh is not a gain. With no gain yet, every completed research run counts.
    research_runs_since_gain: int
    # Prediction dates with a realized result for the champion after this run.
    champion_validated_dates: int
    # When the champion's first prediction date matures. None once it has a validated date.
    first_outcome_due: date | None
    # Failed research runs in a row just before this run, the streak this run ended.
    consecutive_failed_runs: int

    def to_summary(self) -> dict[str, Any]:
        return {
            "research_runs_since_gain": self.research_runs_since_gain,
            "champion_validated_dates": self.champion_validated_dates,
            "first_outcome_due": self.first_outcome_due.isoformat() if self.first_outcome_due else None,
            "consecutive_failed_runs": self.consecutive_failed_runs,
        }


def compute_research_evidence(
    training_run: AutoresearchTrainingRun, *, champion: AutoresearchModel | None, today: date
) -> ResearchEvidence:
    """Read after the run's completion is saved, so the run counts as completed and its promotion as a gain."""
    pipeline = training_run.pipeline
    runs = schedule_runs_for([pipeline.pk], pipeline.team_id).get(pipeline.pk, [])
    last_gain_at = (
        AutoresearchModel.objects.for_team(pipeline.team_id)
        .filter(
            pipeline=pipeline,
            metrics__promotion_reason="beat_champion",
            # A rolled-back promotion records champion_promoted false on its run.
            source_training_run__summary__champion_promoted=True,
        )
        .aggregate(latest=Max("source_training_run__created_at"))["latest"]
    )
    research_runs_since_gain = sum(
        1
        for run in runs
        if run.status == AutoresearchTrainingRun.Status.COMPLETED
        and run.kickoff_reason != AutoresearchTrainingRun.KickoffReason.RESCUE
        and (last_gain_at is None or run.created_at > last_gain_at)
    )
    champion_validated_dates = validated_dates(champion) if champion is not None else 0
    return ResearchEvidence(
        research_runs_since_gain=research_runs_since_gain,
        champion_validated_dates=champion_validated_dates,
        first_outcome_due=(
            _first_outcome_due(champion, today=today)
            if champion is not None and champion_validated_dates == 0
            else None
        ),
        consecutive_failed_runs=trailing_failed_research_runs(
            run for run in runs if run.created_at < training_run.created_at
        ),
    )


def validated_dates(champion: AutoresearchModel) -> int:
    """The prediction dates with a realized result for the champion, at most ``EVIDENCE_VALIDATION_GROUPS``."""
    model_key = str(champion.pk)
    runs = latest_validation_runs(champion.team_id, champion.pipeline, limit=EVIDENCE_VALIDATION_GROUPS)
    return len({run.metrics["prediction_date"] for run in runs if model_key in (run.metrics.get("per_model") or {})})


def _first_outcome_due(champion: AutoresearchModel, *, today: date) -> date:
    """
    When validation can first check the earliest date the champion scored, shadow runs and
    backfills included. A champion that has scored nothing yet scores from today at the earliest.
    """
    scored = [
        matures_at(date.fromisoformat(prediction_date), horizon_days)
        for prediction_date, horizon_days in AutoresearchRun.objects.for_team(champion.team_id)
        .filter(
            model=champion,
            run_type=AutoresearchRun.RunType.INFERENCE,
            status=AutoresearchRun.Status.COMPLETED,
            rows_scored__gt=0,
            metrics__has_key="prediction_date",
        )
        .values_list("metrics__prediction_date", "metrics__horizon_days")
        if isinstance(horizon_days, int)
    ]
    return min(scored, default=matures_at(today, champion.pipeline.horizon_days)).date()
