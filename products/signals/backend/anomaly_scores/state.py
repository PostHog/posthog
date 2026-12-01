"""The stored state of the train and score split, and the choice between a train step and a score step.

A train step fetches the training history, fits one detector artifact per series, and stores them as
one blob. A score step fetches only the newest buckets and scores them with the stored artifacts. See
`AnomalyScoringState` and `artifacts.py`.
"""

import datetime
import operator
import dataclasses
from collections.abc import Collection, Mapping
from enum import StrEnum
from functools import reduce
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Q, QuerySet

import structlog

from posthog.schema import IntervalType

from posthog.dataclasses import frozen
from posthog.interval_specs import interval_spec
from posthog.models import Team

from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.anomaly_scores.artifacts import delete_artifacts
from products.signals.backend.anomaly_scores.config import (
    DEFAULT_LIMITS,
    NO_AI_JUDGE,
    SCORING_PROFILES,
    AIJudgeConfig,
    AnomalyScoringConfig,
    IntervalScoring,
    ScoringRun,
    resolve_profile,
)
from products.signals.backend.anomaly_scores.scoring import (
    StateIdentity,
    TrainedState,
    buckets_to_score,
    detector_version,
    fit_by_current_version,
    interval_scoring,
    local_scoring,
    model_scoring,
    query_cost,
    scoring_interval,
    state_identity,
    supports_score_step,
    trends_query_for,
)
from products.signals.backend.models import AnomalyScoringState

logger = structlog.get_logger(__name__)


class TrainDue(StrEnum):
    """Whether a stored model must be replaced before the next score step."""

    NO = "no"
    # The model is past `train_every_buckets`, was fit with older detector settings, or more buckets are due than
    # one visit scores. It still scores, so the score pass keeps the insight current while the train pass has no
    # budget for a refresh.
    SOFT = "soft"
    # No usable model: none stored, a changed interval or query, an older `FIT_VERSION`, too few series, or past
    # `max_model_age_buckets`.
    HARD = "hard"


@frozen
class RunPlan:
    """What one pick does and the ClickHouse queries it sends."""

    queries: int
    # None when the split is off.
    run: ScoringRun | None = None
    # A train step whose model can still score. The score pass changes it to a score step when the train pass
    # does not pick it.
    stale_model: bool = False


@frozen
class ScoreReady:
    """The stored state of an insight that a score step can read."""

    scored_through: datetime.datetime
    # A soft retrain is due. The train pass can pick the insight first.
    stale_model: bool = False
    # The model was fit with older detector settings, at `trained_at`.
    older_version: bool = False
    trained_at: datetime.datetime | None = None


def _schedule_train_due(
    interval: IntervalType,
    *,
    trained_at: datetime.datetime,
    scored_through: datetime.datetime,
    missing_series: int,
    series_count: int,
    now: datetime.datetime,
    timezone: ZoneInfo,
    train_every: int,
    max_model_age: int,
    max_backfill: int,
) -> TrainDue:
    """The retrain triggers that a state row answers alone, without the insight's query."""
    if missing_series * 2 > series_count:
        return TrainDue.HARD
    period = interval_spec(interval).period
    if trained_at + period * max_model_age <= now:
        return TrainDue.HARD
    if trained_at + period * train_every <= now:
        return TrainDue.SOFT
    # More due buckets than one visit scores. A score step scores the newest of them, as a first visit does.
    due = buckets_to_score(
        interval,
        now=now,
        after=scored_through,
        timezone=timezone,
        limits=dataclasses.replace(DEFAULT_LIMITS, max_backfill_buckets=max_backfill + 1),
    )
    return TrainDue.SOFT if due > max_backfill else TrainDue.NO


def train_due(
    state: TrainedState | None,
    *,
    identity: StateIdentity,
    scoring: IntervalScoring,
    now: datetime.datetime,
    timezone: ZoneInfo,
    train_every: int,
    max_model_age: int,
    max_backfill: int,
) -> TrainDue:
    """``scoring`` is the local part of the insight's settings now."""
    if (
        state is None
        or not state.series_keys
        or not state.artifact_key
        or state.scored_through is None
        or model_scoring(state, identity, scoring) is None
    ):
        return TrainDue.HARD
    due = _schedule_train_due(
        identity.interval,
        trained_at=state.trained_at,
        scored_through=state.scored_through,
        missing_series=state.missing_series,
        series_count=len(state.series_keys),
        now=now,
        timezone=timezone,
        train_every=train_every,
        max_model_age=max_model_age,
        max_backfill=max_backfill,
    )
    if due == TrainDue.NO and state.identity.detector_version != identity.detector_version:
        return TrainDue.SOFT
    return due


def plan_run(
    insight: Insight, team: Team, state: TrainedState | None, config: AnomalyScoringConfig, now: datetime.datetime
) -> RunPlan:
    queries = query_cost(insight, team)
    if not config.train_score_split:
        return RunPlan(queries=queries)
    try:
        profile = resolve_profile(team, insight, config.ai_judge)
        query = trends_query_for(insight, profile)
        interval = scoring_interval(query)
        scoring = interval_scoring(profile, interval)
        identity = state_identity(query, scoring, team, config.limits)
        local = local_scoring(scoring)
    except Exception:
        # The scorer fails on the same query and reports the error. A train step charges the larger budget.
        return RunPlan(queries=queries, run=ScoringRun.TRAIN)
    if not supports_score_step(query):
        return RunPlan(queries=queries, run=ScoringRun.TRAIN)
    due = train_due(
        state,
        identity=identity,
        scoring=local,
        now=now,
        timezone=team.timezone_info,
        train_every=config.train_every_buckets[interval],
        max_model_age=config.max_model_age_buckets[interval],
        max_backfill=config.limits.max_backfill_buckets,
    )
    if due == TrainDue.NO:
        return RunPlan(queries=queries, run=ScoringRun.SCORE)
    return RunPlan(queries=queries, run=ScoringRun.TRAIN, stale_model=due == TrainDue.SOFT)


def load_states(
    team: Team, insights: Collection[Insight], ai_judge: AIJudgeConfig = NO_AI_JUDGE
) -> dict[int, TrainedState]:
    """Insight id to the stored state under the model profile of the insight's scoring profile.

    Profiles that share a model profile read the same row, so a project that moves between them keeps its
    models. `plan_run` still checks the identity, so a model that the new profile cannot read trains.
    """
    model_profiles = {insight.id: resolve_profile(team, insight, ai_judge).model_profile for insight in insights}
    if not model_profiles:
        return {}
    rows = AnomalyScoringState.objects.for_team(team.id).filter(insight_id__in=list(model_profiles))
    return {row.insight_id: _from_row(row) for row in rows if model_profiles.get(row.insight_id) == row.profile}


def score_ready_by_insight(
    team: Team, insight_ids: Collection[int], config: AnomalyScoringConfig, now: datetime.datetime
) -> dict[int, ScoreReady]:
    """Insight id to the newest scored bucket of its stored state, for the rows that a score step can read.

    A row with a hard retrain trigger is left out, so its insight goes to the train pass without a plan. A row
    with a soft trigger stays, and is marked stale. A model fit with older detector settings is a soft trigger.
    The query and the profile are not checked here, because they need the insight's query. `plan_run` checks
    them, and the score pass hands an insight that fails them to the train pass.
    """
    if not insight_ids:
        return {}
    rows = (
        AnomalyScoringState.objects.for_team(team.id)
        .filter(insight_id__in=list(insight_ids), scored_through__isnull=False)
        .exclude(artifact_key="")
        .exclude(series_keys=[])
        .values_list(
            "insight_id",
            "profile",
            "interval",
            "detector_version",
            "scoring",
            "trained_at",
            "scored_through",
            "missing_series",
            "series_keys",
        )
    )
    ready: dict[int, ScoreReady] = {}
    scorable = {interval.value: interval for interval in config.train_every_buckets}
    current_versions = _current_detector_versions()
    for (
        insight_id,
        model_profile,
        interval,
        version,
        stored_scoring,
        trained_at,
        scored_through,
        missing_series,
        series_keys,
    ) in rows:
        if scored_through is None or interval not in scorable:
            continue
        older_version = version != current_versions.get((model_profile, interval))
        if older_version and not fit_by_current_version(version, _scoring_from_row(stored_scoring)):
            continue
        due = _schedule_train_due(
            scorable[interval],
            trained_at=trained_at,
            scored_through=scored_through,
            missing_series=missing_series,
            series_count=len(series_keys),
            now=now,
            timezone=team.timezone_info,
            train_every=config.train_every_buckets[scorable[interval]],
            max_model_age=config.max_model_age_buckets[scorable[interval]],
            max_backfill=config.limits.max_backfill_buckets,
        )
        if due == TrainDue.HARD:
            continue
        previous = ready.get(insight_id)
        if previous is None or scored_through > previous.scored_through:
            ready[insight_id] = ScoreReady(
                scored_through=scored_through,
                stale_model=due == TrainDue.SOFT or older_version,
                older_version=older_version,
                trained_at=trained_at,
            )
    return ready


def score_ready_rows(
    max_model_age: Mapping[IntervalType, int], now: datetime.datetime
) -> QuerySet[AnomalyScoringState]:
    """The state rows that a score step can probably read, for a subquery of the due list read. One query.

    Close to `score_ready_by_insight`, which still decides. It does not check the share of missing series, and it
    does not match the profile of a model on older detector settings.
    """
    rows = AnomalyScoringState.all_teams.filter(scored_through__isnull=False).exclude(artifact_key="")
    # A version is a hash of its settings, and the settings change rarely, so this reads few distinct pairs.
    fit_versions = {
        version
        for version, stored in rows.exclude(scoring__isnull=True)
        .order_by()
        .values_list("detector_version", "scoring")
        .distinct()
        if fit_by_current_version(version, _scoring_from_row(stored))
    }
    readable = current_version() | Q(detector_version__in=fit_versions)
    young = reduce(
        operator.or_,
        (
            Q(interval=interval.value, trained_at__gt=now - interval_spec(interval).period * buckets)
            for interval, buckets in max_model_age.items()
        ),
        Q(pk__in=[]),
    )
    return rows.exclude(series_keys=[]).filter(readable, young)


def current_version() -> Q:
    """The state rows fit with the detector version that a train step stores now."""
    return reduce(
        operator.or_,
        (
            Q(profile=model_profile, interval=interval, detector_version=version)
            for (model_profile, interval), version in _current_detector_versions().items()
        ),
        Q(pk__in=[]),
    )


def no_retrain_trigger(config: AnomalyScoringConfig, now: datetime.datetime) -> Q:
    """The state rows on the current detector version that `_schedule_train_due` finds no soft trigger for.

    A bucket here is the fixed period of the interval, so a month or a daylight saving change can move a row by
    one bucket. Use it on `score_ready_rows`, which checks the hard triggers.
    """
    # More buckets are due than one visit scores when `max_backfill_buckets + 1` complete buckets follow the bucket
    # that starts at `scored_through`.
    behind = config.limits.max_backfill_buckets + 2
    young = reduce(
        operator.or_,
        (
            Q(
                interval=interval.value,
                trained_at__gt=now - interval_spec(interval).period * train_every,
                scored_through__gt=now - interval_spec(interval).period * behind,
            )
            for interval, train_every in config.train_every_buckets.items()
        ),
        Q(pk__in=[]),
    )
    return current_version() & young


# nosemgrep: tuple-return-prefer-dataclass -- the (model profile, interval) tuples are dict keys here
def _current_detector_versions() -> dict[tuple[str, str], str]:
    """Model profile and interval to the detector version that a train step stores now."""
    return {
        (profile.model_profile, interval.value): detector_version(local_scoring(scoring), artifacts=True)
        for profile in SCORING_PROFILES
        for interval, scoring in profile.intervals.items()
    }


def load_state(team: Team, insight: Insight, ai_judge: AIJudgeConfig = NO_AI_JUDGE) -> TrainedState | None:
    return load_states(team, [insight], ai_judge).get(insight.id)


def save_state(team: Team, insight_id: int, model_profile: str, state: TrainedState) -> None:
    """Write the state row. A new artifact blob replaces the previous one, which is deleted after the write."""
    scope = AnomalyScoringState.objects.for_team(team.id)
    previous_key = (
        scope.filter(insight_id=insight_id, profile=model_profile).values_list("artifact_key", flat=True).first()
    )
    fields = {
        "interval": state.identity.interval.value,
        "detector_version": state.identity.detector_version,
        "query_hash": state.identity.query_hash,
        "trained_at": state.trained_at,
        "scored_through": state.scored_through,
        "missing_series": state.missing_series,
        "artifact_key": state.artifact_key,
        "artifact_sha256": state.artifact_sha256,
        "series_keys": list(state.series_keys),
        "scoring": None
        if state.scoring is None
        else {"min_points": state.scoring.min_points, "detector": state.scoring.detector},
    }
    # The scope filters on the project's canonical team, and save() writes that team for a new row.
    scope.update_or_create(
        insight_id=insight_id, profile=model_profile, defaults=fields, create_defaults={**fields, "team_id": team.id}
    )
    if previous_key and previous_key != state.artifact_key:
        try:
            delete_artifacts(previous_key)
        except Exception:
            # The row no longer names the blob, so a failed delete leaves an unread blob and nothing else.
            logger.warning("anomaly_scoring_artifact_delete_failed", insight_id=insight_id, exc_info=True)


def invalidate_state(team: Team, insight_id: int, model_profile: str) -> None:
    """Make the next visit of the insight train. The row keeps its blob key, so that train step deletes the blob."""
    AnomalyScoringState.objects.for_team(team.id).filter(insight_id=insight_id, profile=model_profile).update(
        series_keys=[]
    )


def _from_row(row: AnomalyScoringState) -> TrainedState:
    series_keys = row.series_keys if isinstance(row.series_keys, list) else []
    return TrainedState(
        identity=StateIdentity(
            interval=IntervalType(row.interval), detector_version=row.detector_version, query_hash=row.query_hash
        ),
        trained_at=row.trained_at,
        scored_through=row.scored_through,
        series_keys=tuple(str(key) for key in series_keys),
        artifact_key=row.artifact_key,
        artifact_sha256=row.artifact_sha256,
        missing_series=row.missing_series,
        scoring=_scoring_from_row(row.scoring),
    )


def _scoring_from_row(stored: Any) -> IntervalScoring | None:
    if not isinstance(stored, dict) or not isinstance(stored.get("min_points"), int):
        return None
    detector = stored.get("detector")
    return IntervalScoring(min_points=stored["min_points"], detector=detector) if isinstance(detector, dict) else None
