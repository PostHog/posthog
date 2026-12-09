"""The online promotion gate: does a challenger recipe beat the served recipe on live scores?

`training/promotion.py` grades a candidate only against the served model of its own `model_name`, on
a holdout, so it cannot judge another recipe and never reads the online layer. This module does both.
Every day it compares each challenger recipe the serving manifest names with the served recipe, on
the reports both scored on their birth day, and records a verdict. It changes nothing about serving.
The automatic promotion step of the serving publish reads the record, and switches to a recipe that
passed only when the `inbox-ranking-auto-promotion` flag lists it (`recipe_switch_order` in
`promotion.py`).

- **Cohort.** The newborn rows of `inbox_ranking_served_scores` that both recipes scored, pooled
  across daily versions by `model_name`, without the internal team's reports. The evidence window
  starts at the challenger's first scoring day and is capped at `EVIDENCE_WINDOW_DAYS` birth days.
- **Fixed-age outcomes.** A head is graded on "outcome within N days of birth", read from the dt=B+N
  labels of births at least N days old, for every N in `head_ages`. Every report then gets the same
  observation time, so an early read is final and two days' reads are comparable.
- **Metric.** The team-macro within-team AUC, challenger minus served, with an 80% and a 95%
  team-bootstrap interval (`team_interval`, fixed seed), next to each side's AUC and online
  calibration error. The bar reads the 80% interval; the 95% one is recorded for comparison.
- **The bar.** The constants below. A change to the bar is a change to this file, so it is reviewed.

Pure functions over frames, so they are testable without S3. The asset at the bottom owns the S3 and
telemetry plumbing.
"""

import datetime
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd
import dagster

from posthog import settings
from posthog.dataclasses import frozen

from products.signals.backend.ranking.serving_manifest import CHALLENGER_ROLE, SERVED_ROLE
from products.signals.dags.inbox_ranking.common import (
    dataset_bucket,
    partition_object_key,
    read_parquet_if_exists,
    s3_client,
    skip_unconfigured,
)
from products.signals.dags.inbox_ranking.dataset.dag import LABELS_TABLE, STATE_TABLE
from products.signals.dags.inbox_ranking.dataset.queries import LABELS_TEAM_ID
from products.signals.dags.inbox_ranking.training.calibration import calibration_buckets, expected_calibration_error
from products.signals.dags.inbox_ranking.training.dag import (
    COMMON_ASSET_KWARGS,
    _put_json,
    _read_json_if_exists,
    load_snapshots,
)
from products.signals.dags.inbox_ranking.training.gate_record import GateVerdict, online_gate_object_key
from products.signals.dags.inbox_ranking.training.heads import HEADS, Head
from products.signals.dags.inbox_ranking.training.telemetry import (
    TrainingEvent,
    capture_training_events,
    online_gate_decided_event,
    online_gate_evaluated_events,
)
from products.signals.dags.inbox_ranking.training.unseen import (
    POOL_NAME,
    SCORE_COLUMNS,
    SERVED_SCORES_TABLE,
    graded_rows,
    missing_label_columns,
    scored_pool,
    with_model_names,
)
from products.signals.dags.inbox_ranking.training.within_team import group_aucs, summarize_groups, team_interval

ONLINE_GATE_ASSET = "inbox_ranking_online_gate"

EVIDENCE_WINDOW_DAYS = 30
# The outcome ages every head is read at, next to its own full horizon.
FIXED_AGES_DAYS = (1, 3, 7)

# The bar. Each head is judged at its read age, and a head not yet readable there is judged on its
# `FALLBACK_AGE_DAYS` read for flatness and calibration only: it cannot win on an early read.
READ_AGE_DAYS: Mapping[str, int] = {"open": 3, "action": 7, "fixed": 7}
FALLBACK_AGE_DAYS = 3
MIN_BIRTH_DAYS = 7
MIN_GRADED_TEAMS = 100
MIN_POSITIVES = 300
# The win and flat rules read the lower bound of this 80% team-bootstrap interval. One-sided, a lower
# bound above zero is about 90% confidence that the challenger is better.
BAR_INTERVAL_PERCENTILES = (10.0, 90.0)
WIN_MIN_DELTA = 0.015
FLAT_MIN_DELTA = -0.01
FLAT_MIN_INTERVAL_LOW = -0.03
ECE_MAX_EXCESS = 0.02
STABLE_DAYS = 3


def head_ages(head: Head) -> tuple[int, ...]:
    return tuple(sorted({*(age for age in FIXED_AGES_DAYS if age <= head.horizon_days), head.horizon_days}))


ALL_AGES_DAYS: tuple[int, ...] = tuple(sorted({age for head in HEADS for age in head_ages(head)}))


@frozen
class AgeRead:
    """One challenger against the served recipe on one head, at one outcome age."""

    head: str
    age_days: int
    birth_days: int
    rows: int
    positives: int
    # Teams with both outcome classes: the only teams the within-team AUC reads.
    graded_teams: int
    challenger_auc: float | None
    served_auc: float | None
    delta: float | None
    # The 95% interval, recorded next to the 80% one the bar reads.
    interval_low: float | None
    interval_high: float | None
    bar_interval_low: float | None
    bar_interval_high: float | None
    challenger_ece: float | None
    served_ece: float | None

    def meets_floors(self) -> bool:
        return (
            self.birth_days >= MIN_BIRTH_DAYS
            and self.graded_teams >= MIN_GRADED_TEAMS
            and self.positives >= MIN_POSITIVES
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "head": self.head,
            "age_days": self.age_days,
            "birth_days": self.birth_days,
            "rows": self.rows,
            "positives": self.positives,
            "graded_teams": self.graded_teams,
            "challenger_auc": self.challenger_auc,
            "served_auc": self.served_auc,
            "delta": self.delta,
            "interval_low": self.interval_low,
            "interval_high": self.interval_high,
            "bar_interval_low": self.bar_interval_low,
            "bar_interval_high": self.bar_interval_high,
            "challenger_ece": self.challenger_ece,
            "served_ece": self.served_ece,
            "meets_floors": self.meets_floors(),
        }


@frozen
class BarResult:
    """Whether one day's evidence meets the bar, before the stability rule."""

    enough_evidence: bool
    met: bool
    reasons: tuple[str, ...]
    winning_heads: tuple[str, ...]
    # The age each head was judged at, or None when neither its read age nor the fallback is readable.
    decided_ages: Mapping[str, int | None]


@frozen
class ChallengerDecision:
    model_name: str
    verdict: GateVerdict
    bar: BarResult
    consecutive_days_met: int
    reasons: tuple[str, ...]


def manifest_recipes(scores: pd.DataFrame) -> tuple[str | None, tuple[str, ...]]:
    """The served recipe and the challenger recipes that scored one day's newborns.

    Read from the scores, not from `served.json` or the manifest, so a re-run of the partition reads
    the recipes of the day it grades. A served pointer moved part of the way through the day leaves
    two served names, and the one that scored more reports is the served recipe.
    """
    served = scores.loc[scores["model_role"] == SERVED_ROLE].groupby("model_name")["report_id"].nunique()
    if served.empty:
        return None, ()
    served_name = str(served.sort_index().idxmax())
    challengers = scores.loc[scores["model_role"] == CHALLENGER_ROLE, "model_name"].unique()
    return served_name, tuple(sorted(str(name) for name in challengers if name != served_name))


def graded_window(
    scores_by_day: Mapping[datetime.date, pd.DataFrame],
    labels_by_day: Mapping[datetime.date, pd.DataFrame],
    head: Head,
    age_days: int,
) -> pd.DataFrame:
    """The in-cohort rows of every recipe for `head`, graded on the outcome `age_days` after birth.

    A birth day whose dt=B+age labels do not exist yet, or were never written, adds no row, so every
    row has had exactly `age_days` to show its outcome. Labels that lack a column the head reads add
    no row either, because the missing count would grade every report a negative.
    """
    frames: list[pd.DataFrame] = []
    for birth_day, scores in sorted(scores_by_day.items()):
        labels = labels_by_day.get(birth_day + datetime.timedelta(days=age_days))
        head_scores = scores[scores["head"] == head.name]
        if labels is None or head_scores.empty or missing_label_columns(labels, head):
            continue
        graded = graded_rows(head_scores, labels, head, pool=POOL_NAME)
        frames.append(graded.loc[graded["in_cohort"]].assign(birth_day=birth_day))
    if not frames:
        return pd.DataFrame(columns=[*SCORE_COLUMNS, "in_cohort", "outcome", "birth_day"])
    return pd.concat(frames, ignore_index=True)


def _one_score_per_report(rows: pd.DataFrame) -> pd.DataFrame:
    """One row per report: the served version's score when the recipe served it, else the earliest.

    A recipe's versions are pooled, and a manifest change during a day can leave one report with a
    score from two versions of it."""
    ordered = rows.assign(_not_served=rows["model_role"] != SERVED_ROLE).sort_values(
        ["report_id", "_not_served", "age_hours", "model_version"], kind="stable"
    )
    return ordered.drop_duplicates("report_id").set_index("report_id")


def paired_outcomes(graded: pd.DataFrame, *, challenger: str, served: str) -> pd.DataFrame:
    """The reports both recipes scored, with one outcome and each side's score.

    The internal team's reports are left out, and so is a row without a team, because the metric is
    read inside one team.
    """
    team = pd.to_numeric(graded["team_id"], errors="coerce")
    external = graded.loc[team.notna().to_numpy() & (team != LABELS_TEAM_ID).to_numpy()]
    challenger_rows = _one_score_per_report(external[external["model_name"] == challenger])
    served_rows = _one_score_per_report(external[external["model_name"] == served])
    paired = challenger_rows.index.intersection(served_rows.index).sort_values()
    return pd.DataFrame(
        {
            "team_id": pd.to_numeric(challenger_rows.loc[paired, "team_id"]).astype("int64").to_numpy(),
            "birth_day": challenger_rows.loc[paired, "birth_day"].to_numpy(),
            "outcome": challenger_rows.loc[paired, "outcome"].astype(bool).to_numpy(),
            "challenger_score": challenger_rows.loc[paired, "score"].astype(float).to_numpy(),
            "served_score": served_rows.loc[paired, "score"].astype(float).to_numpy(),
        },
        index=pd.Index(paired, name="report_id"),
    )


def age_read(paired: pd.DataFrame, head: str, age_days: int) -> AgeRead:
    outcomes = paired["outcome"].to_numpy(dtype=bool)
    teams = paired["team_id"].to_numpy(dtype=object)
    challenger_scores = paired["challenger_score"].to_numpy(dtype=float)
    served_scores = paired["served_score"].to_numpy(dtype=float)
    challenger_groups = group_aucs(outcomes, challenger_scores, teams)
    served_groups = group_aucs(outcomes, served_scores, teams)
    challenger = summarize_groups(challenger_groups)
    served = summarize_groups(served_groups)
    delta = None
    interval: dict[str, Any] = {"low": None, "high": None}
    bar_interval: dict[str, Any] = {"low": None, "high": None}
    if challenger_groups is not None and served_groups is not None and not challenger_groups.empty:
        per_team = challenger_groups["u"] / challenger_groups["pairs"] - served_groups["u"] / served_groups["pairs"]
        delta = float(per_team.mean())
        team_ids = challenger_groups.index
        group_teams = pd.Series(team_ids, index=team_ids)
        interval = team_interval([challenger_groups], [served_groups], group_teams)
        bar_interval = team_interval(
            [challenger_groups], [served_groups], group_teams, percentiles=BAR_INTERVAL_PERCENTILES
        )
    return AgeRead(
        head=head,
        age_days=age_days,
        birth_days=int(paired["birth_day"].nunique()),
        rows=len(paired),
        positives=int(outcomes.sum()),
        graded_teams=challenger.groups,
        challenger_auc=challenger.macro,
        served_auc=served.macro,
        delta=delta,
        interval_low=interval["low"],
        interval_high=interval["high"],
        bar_interval_low=bar_interval["low"],
        bar_interval_high=bar_interval["high"],
        challenger_ece=expected_calibration_error(calibration_buckets(outcomes, challenger_scores)),
        served_ece=expected_calibration_error(calibration_buckets(outcomes, served_scores)),
    )


def _readable(reads: Mapping[int, AgeRead], age_days: int) -> AgeRead | None:
    read = reads.get(age_days)
    return read if read is not None and read.meets_floors() else None


def decide_bar(reads: Mapping[str, Mapping[int, AgeRead]]) -> BarResult:
    """One day's evidence against the bar.

    Every head must be readable at its read age or on its fallback read, and at least one head at its
    read age, or there is not enough evidence. Then the challenger must win on one head at its read
    age, stay practically flat on every head, and be no worse calibrated than the served recipe by
    more than `ECE_MAX_EXCESS` on any head.
    """
    at_read_age: dict[str, AgeRead | None] = {}
    decided: dict[str, AgeRead | None] = {}
    for head in HEADS:
        head_reads = reads.get(head.name, {})
        at_read_age[head.name] = _readable(head_reads, READ_AGE_DAYS[head.name])
        decided[head.name] = at_read_age[head.name] or _readable(head_reads, FALLBACK_AGE_DAYS)
    decided_ages = {name: read.age_days if read else None for name, read in decided.items()}

    unreadable = [name for name, read in decided.items() if read is None]
    if unreadable or not any(at_read_age.values()):
        reasons = tuple(
            f"{name}: below the floors at {READ_AGE_DAYS[name]} and {FALLBACK_AGE_DAYS} days" for name in unreadable
        ) or ("no head is readable at its read age",)
        return BarResult(enough_evidence=False, met=False, reasons=reasons, winning_heads=(), decided_ages=decided_ages)

    winning = tuple(
        name
        for name, read in at_read_age.items()
        if read is not None
        and read.delta is not None
        and read.bar_interval_low is not None
        and read.delta >= WIN_MIN_DELTA
        and read.bar_interval_low > 0
    )
    reasons_list: list[str] = [] if winning else ["no head wins at its read age"]
    judged = {name: read for name, read in decided.items() if read is not None}
    for name, read in judged.items():
        if read.delta is None or read.delta < FLAT_MIN_DELTA:
            reasons_list.append(f"{name}: delta {read.delta} below {FLAT_MIN_DELTA} at {read.age_days} days")
        if read.bar_interval_low is None or read.bar_interval_low < FLAT_MIN_INTERVAL_LOW:
            reasons_list.append(
                f"{name}: interval low {read.bar_interval_low} below {FLAT_MIN_INTERVAL_LOW} at {read.age_days} days"
            )
        if (
            read.challenger_ece is None
            or read.served_ece is None
            or read.challenger_ece - read.served_ece > ECE_MAX_EXCESS
        ):
            reasons_list.append(
                f"{name}: calibration error {read.challenger_ece} against served {read.served_ece}"
                f" at {read.age_days} days"
            )
    return BarResult(
        enough_evidence=True,
        met=not reasons_list,
        reasons=tuple(reasons_list),
        winning_heads=winning,
        decided_ages=decided_ages,
    )


def previous_days_met(previous: Mapping[str, Any] | None, *, model_name: str, served_model_name: str) -> int:
    """How many consecutive days up to the previous partition the challenger met the bar against the
    same served recipe. A missing record breaks the run, so a failed day never counts as a pass."""
    if previous is None or previous.get("served_model_name") != served_model_name:
        return 0
    for challenger in previous.get("challengers", []):
        if challenger.get("model_name") == model_name:
            return int(challenger.get("consecutive_days_met") or 0)
    return 0


def decide_challenger(model_name: str, bar: BarResult, *, previous_days: int) -> ChallengerDecision:
    if not bar.enough_evidence:
        return ChallengerDecision(
            model_name=model_name,
            verdict=GateVerdict.NOT_ENOUGH_EVIDENCE,
            bar=bar,
            consecutive_days_met=0,
            reasons=bar.reasons,
        )
    if not bar.met:
        return ChallengerDecision(
            model_name=model_name, verdict=GateVerdict.FAIL, bar=bar, consecutive_days_met=0, reasons=bar.reasons
        )
    days = previous_days + 1
    if days < STABLE_DAYS:
        return ChallengerDecision(
            model_name=model_name,
            verdict=GateVerdict.FAIL,
            bar=bar,
            consecutive_days_met=days,
            reasons=(f"stability: met the bar on {days} of {STABLE_DAYS} consecutive days",),
        )
    return ChallengerDecision(
        model_name=model_name, verdict=GateVerdict.PASS, bar=bar, consecutive_days_met=days, reasons=()
    )


def bar_constants() -> dict[str, object]:
    return {
        "evidence_window_days": EVIDENCE_WINDOW_DAYS,
        "read_age_days": dict(READ_AGE_DAYS),
        "fallback_age_days": FALLBACK_AGE_DAYS,
        "min_birth_days": MIN_BIRTH_DAYS,
        "min_graded_teams": MIN_GRADED_TEAMS,
        "min_positives": MIN_POSITIVES,
        "bar_interval_percentiles": list(BAR_INTERVAL_PERCENTILES),
        "win_min_delta": WIN_MIN_DELTA,
        "flat_min_delta": FLAT_MIN_DELTA,
        "flat_min_interval_low": FLAT_MIN_INTERVAL_LOW,
        "ece_max_excess": ECE_MAX_EXCESS,
        "stable_days": STABLE_DAYS,
    }


@frozen
class ChallengerGate:
    decision: ChallengerDecision
    first_scoring_day: datetime.date | None
    reads: tuple[AgeRead, ...]


def evaluate_challenger(
    model_name: str,
    *,
    served_model_name: str,
    graded_by_head_age: Mapping[tuple[str, int], pd.DataFrame],
    previous: Mapping[str, Any] | None,
) -> ChallengerGate:
    reads: dict[str, dict[int, AgeRead]] = {}
    first_scoring_day: datetime.date | None = None
    for (head_name, age_days), graded in sorted(graded_by_head_age.items()):
        paired = paired_outcomes(graded, challenger=model_name, served=served_model_name)
        if len(paired):
            earliest = min(paired["birth_day"])
            first_scoring_day = earliest if first_scoring_day is None else min(first_scoring_day, earliest)
        reads.setdefault(head_name, {})[age_days] = age_read(paired, head_name, age_days)
    bar = decide_bar(reads)
    decision = decide_challenger(
        model_name,
        bar,
        previous_days=previous_days_met(previous, model_name=model_name, served_model_name=served_model_name),
    )
    return ChallengerGate(
        decision=decision,
        first_scoring_day=first_scoring_day,
        reads=tuple(read for head_reads in reads.values() for read in head_reads.values()),
    )


def gate_record(
    *,
    partition_key: str,
    window_start: datetime.date,
    served_model_name: str | None,
    gates: Sequence[ChallengerGate],
    skip_reason: str | None = None,
) -> dict[str, Any]:
    """The partition's record. It holds no run id or wall-clock time, so a re-run writes it again
    byte for byte."""
    return {
        "partition": partition_key,
        "window_start": window_start.isoformat(),
        "served_model_name": served_model_name,
        "skip_reason": skip_reason,
        "bar": bar_constants(),
        "challengers": [
            {
                "model_name": gate.decision.model_name,
                "first_scoring_day": gate.first_scoring_day.isoformat() if gate.first_scoring_day else None,
                "verdict": gate.decision.verdict.value,
                "bar_met": gate.decision.bar.met,
                "consecutive_days_met": gate.decision.consecutive_days_met,
                "reasons": list(gate.decision.reasons),
                "winning_heads": list(gate.decision.bar.winning_heads),
                "decided_age_days": dict(gate.decision.bar.decided_ages),
                "reads": [_plain_read(read) for read in gate.reads],
            }
            for gate in gates
        ],
    }


def _plain_read(read: AgeRead) -> dict[str, object]:
    return {key: value.item() if isinstance(value, np.generic) else value for key, value in read.as_dict().items()}


def gate_events(*, run_id: str, served_model_name: str, gates: Sequence[ChallengerGate]) -> list[TrainingEvent]:
    events: list[TrainingEvent] = []
    for gate in gates:
        events.extend(
            online_gate_evaluated_events(
                run_id=run_id,
                model_name=gate.decision.model_name,
                served_model_name=served_model_name,
                reads=[
                    {
                        **_plain_read(read),
                        "read_age_days": READ_AGE_DAYS[read.head],
                        "decided": gate.decision.bar.decided_ages.get(read.head) == read.age_days,
                    }
                    for read in gate.reads
                ],
            )
        )
        events.append(
            online_gate_decided_event(
                run_id=run_id,
                model_name=gate.decision.model_name,
                served_model_name=served_model_name,
                verdict=gate.decision.verdict.value,
                bar_met=gate.decision.bar.met,
                consecutive_days_met=gate.decision.consecutive_days_met,
                reasons=gate.decision.reasons,
                winning_heads=gate.decision.bar.winning_heads,
                first_scoring_day=gate.first_scoring_day.isoformat() if gate.first_scoring_day else None,
            )
        )
    return events


_EVIDENCE_MAPPING = dagster.TimeWindowPartitionMapping(
    start_offset=-(EVIDENCE_WINDOW_DAYS - 1),
    end_offset=0,
    allow_nonexistent_upstream_partitions=True,
)


def _window_scores(
    client, bucket: str, prefix: str, days: Sequence[datetime.date]
) -> dict[datetime.date, pd.DataFrame]:
    """The newborn scores of each day that has them. A day before the scores asset existed, or one
    written under an older pool definition, is not part of the cohort."""
    scores_by_day: dict[datetime.date, pd.DataFrame] = {}
    for day in days:
        table = read_parquet_if_exists(
            client, bucket, partition_object_key(prefix, SERVED_SCORES_TABLE, day.isoformat())
        )
        if table is None:
            continue
        scores = with_model_names(table.to_pandas())
        if not scores.empty and scored_pool(scores) == POOL_NAME:
            scores_by_day[day] = scores
    return scores_by_day


@dagster.asset(
    name=ONLINE_GATE_ASSET,
    deps=[
        "inbox_ranking_unseen_graded",
        dagster.AssetDep(SERVED_SCORES_TABLE, partition_mapping=_EVIDENCE_MAPPING),
        dagster.AssetDep(STATE_TABLE, partition_mapping=_EVIDENCE_MAPPING),
        dagster.AssetDep(LABELS_TABLE, partition_mapping=_EVIDENCE_MAPPING),
    ],
    **COMMON_ASSET_KWARGS,
)
def inbox_ranking_online_gate(context: dagster.AssetExecutionContext) -> None:
    """Record each challenger recipe's verdict against the served recipe on live scores. See the
    module docstring for the bar. It runs after the manifest publish and nothing depends on it, so
    a failure here never holds back what the sweep serves."""
    if skip_unconfigured(context):
        return
    partition_key = context.partition_key
    bucket, prefix, client = dataset_bucket(), settings.INBOX_RANKING_DATASET_S3_PREFIX, s3_client()
    day = datetime.date.fromisoformat(partition_key)
    window = [day - datetime.timedelta(days=offset) for offset in range(EVIDENCE_WINDOW_DAYS - 1, -1, -1)]
    key = online_gate_object_key(prefix, partition_key)

    scores_by_day = _window_scores(client, bucket, prefix, window)
    served_model_name, challengers = (
        manifest_recipes(scores_by_day[max(scores_by_day)]) if scores_by_day else (None, ())
    )
    if served_model_name is None or not challengers:
        reason = "no served recipe in the window" if served_model_name is None else "no challenger recipe"
        context.log.warning(f"online gate dt={partition_key}: {reason}")
        _put_json(
            client,
            bucket,
            key,
            gate_record(
                partition_key=partition_key,
                window_start=window[0],
                served_model_name=served_model_name,
                gates=[],
                skip_reason=reason,
            ),
        )
        context.add_output_metadata({"skip_reason": dagster.MetadataValue.text(reason)})
        return

    snapshots = load_snapshots(client, bucket, prefix, window, required=day, birth_horizons=ALL_AGES_DAYS)
    labels_by_day = {date: snapshot.labels for date, snapshot in snapshots.items()}
    graded_by_head_age = {
        (head.name, age_days): graded_window(scores_by_day, labels_by_day, head, age_days)
        for head in HEADS
        for age_days in head_ages(head)
    }
    previous = _read_json_if_exists(
        client, bucket, online_gate_object_key(prefix, (day - datetime.timedelta(days=1)).isoformat())
    )
    gates = [
        evaluate_challenger(
            name, served_model_name=served_model_name, graded_by_head_age=graded_by_head_age, previous=previous
        )
        for name in challengers
    ]
    _put_json(
        client,
        bucket,
        key,
        gate_record(
            partition_key=partition_key, window_start=window[0], served_model_name=served_model_name, gates=gates
        ),
    )
    for gate in gates:
        context.log.info(
            f"online gate {gate.decision.model_name} vs {served_model_name}: {gate.decision.verdict.value}"
            f" ({'; '.join(gate.decision.reasons) or 'met the bar'})"
        )
    context.add_output_metadata(
        {
            "served_model_name": dagster.MetadataValue.text(served_model_name),
            "verdicts": dagster.MetadataValue.json(
                {gate.decision.model_name: gate.decision.verdict.value for gate in gates}
            ),
            "s3_key": dagster.MetadataValue.text(f"s3://{bucket}/{key}"),
        }
    )
    capture_training_events(
        context,
        partition_key,
        gate_events(run_id=context.run_id, served_model_name=served_model_name, gates=gates),
    )
