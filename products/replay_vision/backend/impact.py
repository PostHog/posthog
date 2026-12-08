"""Who a scanner's findings affected: counted from observations, exportable as a static cohort."""

from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Count, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from posthog.models.user import User

from products.cohorts.backend.models.cohort import Cohort
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationVerdict,
    ReplayObservation,
    annotate_output_number,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.observation_selection import carries_any_tag_q, fixed_tag_vocabulary

DEFAULT_IMPACT_WINDOW_DAYS = 30
# Bounds the synchronous in-request insert.
MAX_COHORT_DISTINCT_IDS = 10_000
# Stable prefix so Vision can re-identify its own cohorts.
COHORT_NAME_PREFIX = "Matched by "

# A distinct_id may still be an anonymous device id, not an identified person.
_HAS_USER = ~Q(distinct_id__isnull=True) & ~Q(distinct_id="")


@dataclass(frozen=True)
class ScannerImpact:
    affected_sessions: int
    affected_users: int
    sessions_without_user: int
    window_days: int


def affected_observations(
    scanner: ReplayScanner,
    window_days: int,
    *,
    verdict: ObservationVerdict | None = None,
    tag: str | None = None,
    min_score: float | None = None,
    max_score: float | None = None,
    observations: QuerySet[ReplayObservation] | None = None,
) -> QuerySet[ReplayObservation]:
    """Succeeded observations matching the type's impact predicate; raises ValueError on invalid qualifiers.

    `observations` narrows the rows counted, e.g. to the ones the caller may read.
    """
    since = timezone.now() - timedelta(days=window_days)
    base = (
        (ReplayObservation.objects.all() if observations is None else observations)
        .annotate(
            # Session time, not scan time: backfills must not count as current impact.
            _affected_at=Coalesce("session_started_at", "created_at"),
        )
        .filter(
            scanner=scanner,
            team_id=scanner.team_id,
            status=ObservationStatus.SUCCEEDED,
            _affected_at__gte=since,
        )
    )
    scanner_type = scanner.scanner_type
    has_scores = min_score is not None or max_score is not None

    if scanner_type == ScannerType.MONITOR:
        if tag or has_scores:
            raise ValueError("Monitor impact is verdict-based; tag and score filters don't apply.")
        return base.filter(scanner_result__model_output__verdict=verdict or ObservationVerdict.YES)

    if verdict is not None:
        raise ValueError("Only monitors produce verdicts; `verdict` doesn't apply.")

    if scanner_type == ScannerType.CLASSIFIER:
        if has_scores:
            raise ValueError("Classifiers don't produce scores; use `tag` instead.")
        if not tag:
            raise ValueError("Classifier impact requires `tag`: the tag whose affected users you want.")
        # Same predicate as the observations list filter.
        return base.filter(carries_any_tag_q([tag], fixed_tag_vocabulary([scanner])))

    if scanner_type == ScannerType.SCORER:
        if tag:
            raise ValueError("Scorers don't produce tags; use `min_score`/`max_score` instead.")
        if not has_scores:
            raise ValueError("Scorer impact requires `min_score` and/or `max_score`.")
        qs = annotate_output_number(base, "score", "_score")
        # Literal dict keys: django-stubs can't see the helper's annotation, so plain kwargs fail mypy.
        if min_score is not None:
            qs = qs.filter(**{"_score__gte": min_score})
        if max_score is not None:
            qs = qs.filter(**{"_score__lte": max_score})
        return qs

    raise ValueError(f"Impact is not available for {scanner_type} scanners.")


def compute_scanner_impact(
    scanner: ReplayScanner,
    window_days: int = DEFAULT_IMPACT_WINDOW_DAYS,
    *,
    verdict: ObservationVerdict | None = None,
    tag: str | None = None,
    min_score: float | None = None,
    max_score: float | None = None,
    observations: QuerySet[ReplayObservation] | None = None,
) -> ScannerImpact:
    aggregates = affected_observations(
        scanner,
        window_days,
        verdict=verdict,
        tag=tag,
        min_score=min_score,
        max_score=max_score,
        observations=observations,
    ).aggregate(
        affected_sessions=Count("session_id", distinct=True),
        affected_users=Count("distinct_id", filter=_HAS_USER, distinct=True),
        sessions_without_user=Count("session_id", filter=~_HAS_USER, distinct=True),
    )
    return ScannerImpact(window_days=window_days, **aggregates)


def _qualifier_label(
    verdict: ObservationVerdict | None, tag: str | None, min_score: float | None, max_score: float | None
) -> str:
    # A plain monitor cohort has always meant verdict yes, so only the other verdicts get a label.
    if verdict and verdict != ObservationVerdict.YES:
        return f", verdict {verdict}"
    if tag:
        return f", tag {tag}"
    if min_score is not None and max_score is not None:
        return f", score {min_score:g} to {max_score:g}"
    if min_score is not None:
        return f", score {min_score:g}+"
    if max_score is not None:
        return f", score up to {max_score:g}"
    return ""


def create_affected_cohort(
    scanner: ReplayScanner,
    user: User | None,
    window_days: int = DEFAULT_IMPACT_WINDOW_DAYS,
    *,
    verdict: ObservationVerdict | None = None,
    tag: str | None = None,
    min_score: float | None = None,
    max_score: float | None = None,
    observations: QuerySet[ReplayObservation] | None = None,
) -> tuple[Cohort, int]:
    """Static cohort of matched users; returns (cohort, real member count). Raises ValueError when not creatable."""
    distinct_ids = list(
        affected_observations(
            scanner,
            window_days,
            verdict=verdict,
            tag=tag,
            min_score=min_score,
            max_score=max_score,
            observations=observations,
        )
        .filter(_HAS_USER)
        .values_list("distinct_id", flat=True)
        .distinct()[: MAX_COHORT_DISTINCT_IDS + 1]
    )
    if not distinct_ids:
        raise ValueError("No users in the window to save as a cohort.")
    if len(distinct_ids) > MAX_COHORT_DISTINCT_IDS:
        raise ValueError(f"Too many users to save as one cohort (over {MAX_COHORT_DISTINCT_IDS:,}). Narrow the window.")

    qualifier = _qualifier_label(verdict, tag, min_score, max_score)
    cohort = Cohort.objects.create(
        team_id=scanner.team_id,
        name=f"{COHORT_NAME_PREFIX}{scanner.name}{qualifier} ({timezone.now().date().isoformat()})"[:400],
        description=(
            f"Users matched by the '{scanner.name}' scanner{qualifier} in the last {window_days} days. Static snapshot."
        ),
        is_static=True,
        created_by=user,
    )
    try:
        cohort.insert_users_by_list(distinct_ids, team_id=scanner.team_id, raise_on_error=True)
    except Exception:
        # Don't leave a partial cohort behind.
        cohort.delete()
        raise
    cohort.refresh_from_db()
    # Person-less ids are dropped and merged persons dedupe during insert.
    inserted = cohort.count or 0
    if inserted == 0:
        cohort.delete()
        raise ValueError("None of the matched users have a person profile to add to a cohort.")
    return cohort, inserted
