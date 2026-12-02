"""The breakdown of a scoped scanner: how its own answers differ between the groups its scope labels.

The stored column is `group_key`, which predates this name; the API says breakdown throughout.

A scope labels every session it admits, so a scanner can compare its results against itself: by
experiment variant today, by funnel step next. The aggregate is per answer format, because what
"different" means depends on what the scanner answers: a verdict mix for a monitor, tag shares for
a classifier, a score distribution for a scorer, and prose for a summarizer.

Counts come from Postgres on every call, so they never lag the observations.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Avg, Count, F, FloatField, Max, Min, Q, QuerySet, TextField
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce

from posthog.dataclasses import frozen

from products.replay_vision.backend.models.replay_observation import ObservationStatus, ReplayObservation
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.scanner_access import snapshot_experiment_scope_q
from products.replay_vision.backend.scope.load import stored_scope

# A share is of the answers read, not of every answer the scanner ever gave, so one request's
# work stays finite however long a scanner has run.
CLASSIFIER_ROWS_READ = 10_000

# How many of a breakdown's most common tags the classifier aggregate names. The rest fall into
# the count, so one with a long freeform tail still reports an honest denominator.
TOP_TAGS_PER_BREAKDOWN = 10


@frozen
class MonitorMix:
    """How a monitor's verdicts split inside one breakdown.

    `other` holds anything that is not one of the three verdicts, so the parts always reconcile
    with the breakdown's own count. It is zero for every answer a monitor writes today, and exists
    so widening the verdicts does not silently drop the new one from the comparison.
    """

    kind: str
    yes: int
    no: int
    inconclusive: int
    other: int


@frozen
class TagShare:
    tag: str
    observations: int


@frozen
class ClassifierMix:
    """Which tags a classifier gave inside one breakdown, most used first.

    `observations` counts the breakdown's answers, not the tags: one answer can carry several tags, so
    the shares are per answer and do not sum to it.
    """

    kind: str
    observations: int
    tags: tuple[TagShare, ...]


@frozen
class ScorerSpread:
    """How a scorer's numbers landed inside one breakdown."""

    kind: str
    mean: float | None
    minimum: float | None
    maximum: float | None


@frozen
class BreakdownReadout:
    key: str
    observations: int
    distinct_people: int
    # None for a format with no numeric aggregate, such as a summarizer, whose comparison is prose.
    mix: MonitorMix | ClassifierMix | ScorerSpread | None


@frozen
class BreakdownWindow:
    total_observations: int
    first_observation_at: Any
    last_observation_at: Any


@frozen
class ScannerBreakdownReadout:
    """`kind` is the scope's, so a reader can tell variants from funnel steps without re-reading the scanner."""

    kind: str | None
    output_kind: str
    breakdowns: tuple[BreakdownReadout, ...]
    unattributed_count: int
    window: BreakdownWindow


def breakdown_label() -> Coalesce:
    """The breakdown a row fell in, from whichever store carries it.

    `group_key` is the indexed column every new observation writes. Rows scanned before that are
    labelled only inside `scanner_result`, so they are read through the JSON until the backfill
    fills the column for them. Dropping this fallback is part of the cleanup that drops the older
    stores.

    The column wins whenever it is set, so a backfill that derives it from anything but the result
    is where a mislabel would become permanent and invisible. The two are written together here,
    which is what keeps them in step for everything scanned from now on.
    """
    return Coalesce(F("group_key"), KT("scanner_result__experiment_variant"), output_field=TextField())


def scanner_breakdown_readout(
    scanner: ReplayScanner, observations: QuerySet[ReplayObservation]
) -> ScannerBreakdownReadout:
    """The breakdown over observations the caller may already read.

    `observations` arrives pre-filtered by the caller's access, so this adds the scope's labelling
    and nothing about who may see what.

    The counts and the per-format aggregate are separate queries, so they run under one repeatable
    read. Without it a scan completing between them lets a verdict mix exceed the observations
    beside it, and a share built from the two reads past 100%.
    """
    with _one_snapshot():
        return _readout(scanner, observations)


@contextmanager
def _one_snapshot() -> Iterator[None]:
    """Hold every read of one breakdown at the same moment. A caller's own transaction wins."""
    opens_transaction = not connections[DEFAULT_DB_ALIAS].in_atomic_block
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        if opens_transaction:
            with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield


def _readout(scanner: ReplayScanner, observations: QuerySet[ReplayObservation]) -> ScannerBreakdownReadout:
    scope = stored_scope(scanner) or {}
    rows = observations.filter(status=ObservationStatus.SUCCEEDED)
    experiment_id = scope.get("experiment_id")
    if experiment_id is not None:
        # Only the rows scanned for the experiment this scanner watches now. A scanner can be moved
        # between experiments and keeps its earlier observations, and two experiments can both have
        # a `control`, so counting all of them would compare one experiment's arm against another's.
        # The snapshot is frozen at scan time, which makes it the honest record.
        rows = rows.filter(snapshot_experiment_scope_q(experiment_ids=[experiment_id]))
    succeeded = rows.annotate(breakdown=breakdown_label())

    window = succeeded.aggregate(
        total=Count("id"),
        unattributed=Count("id", filter=Q(breakdown__isnull=True)),
        first=Min("completed_at"),
        last=Max("completed_at"),
    )
    attributed = succeeded.filter(breakdown__isnull=False)
    counts = {
        row["breakdown"]: row
        for row in attributed.values("breakdown").annotate(
            observations=Count("id"), distinct_people=Count("distinct_id", distinct=True)
        )
    }

    mixes = _mixes_by_breakdown(scanner.scanner_type, attributed)

    breakdowns = tuple(
        BreakdownReadout(
            key=key,
            observations=counts[key]["observations"] if key in counts else 0,
            distinct_people=counts[key]["distinct_people"] if key in counts else 0,
            mix=mixes.get(key),
        )
        for key in _breakdown_keys(scanner, scope, counts)
    )
    return ScannerBreakdownReadout(
        kind=scope.get("kind"),
        output_kind=scanner.scanner_type,
        breakdowns=breakdowns,
        unattributed_count=window["unattributed"],
        window=BreakdownWindow(
            total_observations=window["total"],
            first_observation_at=window["first"],
            last_observation_at=window["last"],
        ),
    )


def _breakdown_keys(scanner: ReplayScanner, scope: dict[str, Any], counts: dict[str, Any]) -> list[str]:
    """Watched keys first, in the scope's own order, so one with no observations yet still shows.

    A key seen in observations but no longer watched follows them, because its answers are still
    part of what the scanner found.
    """
    watched = [key for key in (scope.get("variants") or []) if isinstance(key, str)]
    if not watched:
        # The two older stores could leave `variants` unset to mean every variant, so the
        # experiment's own list stands in. Without it a watched arm with no observations yet is
        # missing from the comparison rather than showing as zero.
        watched = _experiment_variants(scanner, scope.get("experiment_id"))
    return watched + sorted(key for key in counts if key not in watched)


def _experiment_variants(scanner: ReplayScanner, experiment_id: Any) -> list[str]:
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import experiment_prompt_context  # noqa: PLC0415

    if not isinstance(experiment_id, int):
        return []
    context = experiment_prompt_context(scanner.team, experiment_id=experiment_id)
    return [variant.key for variant in context.variants] if context is not None else []


def _mixes_by_breakdown(
    scanner_type: str, attributed: QuerySet[ReplayObservation]
) -> Mapping[str, MonitorMix | ClassifierMix | ScorerSpread]:
    """The per-format aggregate for every breakdown, or nothing for a format whose comparison is prose."""
    if scanner_type == ScannerType.MONITOR:
        return {
            row["breakdown"]: MonitorMix(
                kind="monitor",
                yes=row["yes"],
                no=row["no"],
                inconclusive=row["inconclusive"],
                other=row["counted"] - row["yes"] - row["no"] - row["inconclusive"],
            )
            for row in attributed.annotate(verdict=KT("scanner_result__model_output__verdict"))
            .values("breakdown")
            .annotate(
                yes=Count("id", filter=Q(verdict="yes")),
                no=Count("id", filter=Q(verdict="no")),
                inconclusive=Count("id", filter=Q(verdict="inconclusive")),
                counted=Count("id"),
            )
        }
    if scanner_type == ScannerType.SCORER:
        return {
            row["breakdown"]: ScorerSpread(
                kind="scorer", mean=row["mean"], minimum=row["minimum"], maximum=row["maximum"]
            )
            # Cast unguarded: `ScorerOutput.score` is a float and both writers validate, so a row
            # that fails it is corrupt rather than merely odd, and a 500 that names the column beats
            # an average quietly computed from the rows that happened to parse.
            for row in attributed.annotate(value=Cast(KT("scanner_result__model_output__score"), FloatField()))
            .values("breakdown")
            .annotate(mean=Avg("value"), minimum=Min("value"), maximum=Max("value"))
        }
    if scanner_type == ScannerType.CLASSIFIER:
        return _classifier_mixes(attributed)
    # A summarizer answers in prose, which a scout compares rather than an aggregate.
    return {}


def _classifier_mixes(attributed: QuerySet[ReplayObservation]) -> dict[str, ClassifierMix]:
    """Tag shares per breakdown, counted in Python because the tags are a JSON array per answer.

    Unnesting them in SQL would need a lateral join the ORM cannot express, so the rows are read
    here instead. Two bounds keep one request's work finite on a scanner with a long history:
    `iterator()` streams rather than caching every row on the queryset, and only the newest
    `CLASSIFIER_ROWS_READ` answers are read. A truncated read reports the answers it saw, which
    `ClassifierMix.observations` states, rather than a share of a number it did not count.
    """
    per_breakdown: dict[str, dict[str, int]] = {}
    answers: dict[str, int] = {}
    # Re-annotated rather than taken from the caller's queryset, because the stubs resolve field
    # names from the model and lose an annotation that crosses a function boundary.
    rows = (
        attributed.annotate(breakdown_of_row=breakdown_label())
        .order_by("-completed_at")
        .values_list(
            "breakdown_of_row", "scanner_result__model_output__tags", "scanner_result__model_output__tags_freeform"
        )[:CLASSIFIER_ROWS_READ]
    )
    for breakdown, tags, freeform in rows.iterator():
        answers[breakdown] = answers.get(breakdown, 0) + 1
        counts = per_breakdown.setdefault(breakdown, {})
        # Deduped per answer: `tags` is not normalized on the way in, and a repeat would make a
        # tag's share exceed the answers it was counted from.
        for tag in {tag for tag in list(tags or []) + list(freeform or []) if isinstance(tag, str) and tag}:
            counts[tag] = counts.get(tag, 0) + 1
    return {
        breakdown: ClassifierMix(
            kind="classifier",
            observations=answers[breakdown],
            tags=tuple(
                TagShare(tag=tag, observations=count)
                for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:TOP_TAGS_PER_BREAKDOWN]
            ),
        )
        for breakdown, counts in per_breakdown.items()
    }
