"""Candidate grading rule.

The rule says whether a candidate would replace the incumbent: it is at least as good on every head
the incumbent could read, and it has at least one readable head itself. The incumbent is the served
model when it has the candidate's `model_name`. The rule never moves the served pointer. The daily
serving publish reads the recorded decisions through `auto_promotion_candidate` and moves the
pointer to the newest passing version of the served recipe, and a person can move it at any time
with `inbox_ranking_promote_job`. Before that, the publish can switch to another recipe that the
`inbox-ranking-auto-promotion` flag lists, when the online gate (`online_gate.py`) recorded a stable
pass for it (`recipe_switch_refusal`, `recipe_switch_order`). The rules are pure functions, so they
are testable without S3.

`champion_grades` holds the champion's holdout booster graded on the candidate's holdout, so both
models are compared on one set of reports; the stored AUCs are the fallback for a head without one.

AUC reads the ranking only, so a candidate must also not be worse calibrated than the champion on
those heads. The champion's calibration error comes from the same paired grade. There is no stored
fallback: a champion's stored error was read on its own holdout, which can hold a different base
rate, so a head without a paired error skips this check.

A paired grade also says how many positives the shared holdout holds. Below the head's
`min_holdout_positives` neither model can be read on it, so the head is skipped, not counted as a
regression. A head the candidate did not train still blocks: a candidate must not replace a champion
by losing a head the champion serves. A champion head that is no longer in `HEADS` is not compared:
it was retired, so no candidate trains it.
"""

import datetime
from collections.abc import Collection, Mapping, Sequence
from typing import Any

import pandas as pd

from posthog.dataclasses import frozen

from products.signals.dags.inbox_ranking.training.gate_record import GateVerdict
from products.signals.dags.inbox_ranking.training.heads import HEADS_BY_NAME
from products.signals.dags.inbox_ranking.training.train import HoldoutGrade

# A candidate may be this much worse than the champion on a readable head and still promote: at
# the readability floor the AUC's noise is about this size, so exact dominance would never trigger.
AUC_TOLERANCE = 0.02
# A candidate's holdout calibration error may exceed the champion's paired one by this much and
# still promote. The error is in probability units and a decile read on one holdout is noisy by
# about this much at the readability floor.
ECE_TOLERANCE = 0.02

# A recipe switch waits this many calendar days after the served recipe started to serve, so that
# the served recipe cannot alternate between two recipes whose online reads sit near the bar.
RECIPE_SWITCH_COOLDOWN_DAYS = 7
# `served.json` records `recipe_since` from the release merged at this moment (#148623). That release
# filled the field of a pointer written without it from the pointer's `promoted_at`, which is the
# last promotion within the recipe and not the moment `model_name` changed. Every `model_name` change
# that the release recorded happened after this moment, so an earlier value is such a copy.
RECIPE_SINCE_RECORDED_FROM = datetime.datetime(2026, 12, 6, 13, 7, 10, tzinfo=datetime.UTC)
# The largest share of the newborn reports the served recipe scored that a recipe may leave unscored,
# over the last `SKIP_RATE_WINDOW_DAYS` days, and still be switched to. A report the served recipe
# skips gets no score in the inbox.
MAX_SWITCH_SKIP_RATE = 0.02
SKIP_RATE_WINDOW_DAYS = 7


@frozen
class PromotionDecision:
    promote: bool
    reason: str
    # True when the candidate passed every quality gate.
    gates_passed: bool
    # Champion-readable heads whose shared holdout had too few positives to compare.
    skipped_heads: tuple[str, ...] = ()


@frozen
class AutoPromotion:
    # The version of the served `model_name` to serve, or None when the step skips.
    model_version: str | None
    reason: str


def _readable_aucs(metadata: Mapping[str, Any]) -> dict[str, float]:
    return {
        head["head"]: float(head["holdout_auc"])
        for head in metadata.get("heads", [])
        if head.get("readable") and head.get("holdout_auc") is not None
    }


def decide_promotion(
    candidate: Mapping[str, Any],
    champion: Mapping[str, Any] | None,
    *,
    champion_grades: Mapping[str, HoldoutGrade] | None = None,
    min_holdout_positives: Mapping[str, int] | None = None,
) -> PromotionDecision:
    if not _readable_aucs(candidate):
        return PromotionDecision(promote=False, reason="candidate has no readable head", gates_passed=False)
    if champion is None:
        return PromotionDecision(
            promote=True, reason="no served model of this model_name to compare against", gates_passed=True
        )

    # A backfill replays old partitions, so reject any candidate not newer than the champion to keep
    # the pointer from moving backwards to a stale model. model_version is the partition date, and
    # ISO date strings compare chronologically (same ordering the dataset dag's latest/ stamp relies on).
    if candidate["model_version"] <= champion["model_version"]:
        return PromotionDecision(
            promote=False,
            reason=f"candidate {candidate['model_version']} is not newer than champion {champion['model_version']}",
            gates_passed=False,
        )

    return _compare_to_champion(candidate, champion, champion_grades or {}, min_holdout_positives or {})


def _compare_to_champion(
    candidate: Mapping[str, Any],
    champion: Mapping[str, Any],
    champion_grades: Mapping[str, HoldoutGrade],
    min_holdout_positives: Mapping[str, int],
) -> PromotionDecision:
    candidate_aucs = _readable_aucs(candidate)
    candidate_heads = {head["head"]: head for head in candidate.get("heads", [])}
    skipped: list[str] = []
    for head, stored_auc in _readable_aucs(champion).items():
        if head not in HEADS_BY_NAME:
            continue
        grade = champion_grades.get(head)
        if grade is None:
            # No shared holdout: readability was read on two different holdouts, so compare it as stored.
            candidate_auc = candidate_aucs.get(head)
            if candidate_auc is None:
                return PromotionDecision(
                    promote=False, reason=f"{head} readable on champion but not on candidate", gates_passed=False
                )
            champion_auc = stored_auc
        else:
            if head not in candidate_heads:
                return PromotionDecision(promote=False, reason=f"{head} not trained on candidate", gates_passed=False)
            if grade.positives < min_holdout_positives.get(head, 0):
                skipped.append(head)
                continue
            # The candidate is graded whether or not it cleared its null margin: a weak head fails on its numbers.
            raw_auc = candidate_heads[head].get("holdout_auc")
            if raw_auc is None:
                return PromotionDecision(
                    promote=False, reason=f"{head} has no holdout AUC on candidate", gates_passed=False
                )
            candidate_auc = float(raw_auc)
            champion_auc = grade.auc if grade.auc is not None else stored_auc
        if candidate_auc < champion_auc - AUC_TOLERANCE:
            return PromotionDecision(
                promote=False,
                reason=f"{head} regressed: {candidate_auc:.3f} vs champion {champion_auc:.3f}",
                gates_passed=False,
            )
        champion_ece = grade.expected_calibration_error if grade is not None else None
        raw_ece = candidate_heads.get(head, {}).get("holdout_expected_calibration_error")
        candidate_ece = float(raw_ece) if raw_ece is not None else None
        if champion_ece is not None and candidate_ece is not None and candidate_ece > champion_ece + ECE_TOLERANCE:
            return PromotionDecision(
                promote=False,
                reason=f"{head} calibration regressed: ECE {candidate_ece:.3f} vs champion {champion_ece:.3f}",
                gates_passed=False,
            )
    if skipped:
        return PromotionDecision(
            promote=True,
            reason=f"candidate at or above champion on every comparable head (skipped: {', '.join(skipped)})",
            gates_passed=True,
            skipped_heads=tuple(skipped),
        )
    return PromotionDecision(
        promote=True, reason="candidate at or above champion on every readable head", gates_passed=True
    )


def auto_promotion_candidate(
    pointer: Mapping[str, Any],
    decisions: Mapping[str, Mapping[str, Any]],
    *,
    partition_key: str,
    today: datetime.date,
    interval_days: int,
    held: bool,
    served_override: str | None = None,
) -> AutoPromotion:
    """The version of the served recipe the daily publish serves next, or None and the reason it
    skips.

    `decisions` maps a version of the served `model_name` to its recorded `promotion.json`. Only a
    version newer than the served one and older than `partition_key` is eligible. Such a version
    was already in a manifest as a `recent` model, so it has online scores, and the candidate fit
    for `partition_key` can still be running when the publish starts. A decision counts only when
    it was graded against the served key: after any promotion, an older decision compared the
    candidate with another model. The interval is in calendar days, because the publish runs at
    about the same time each day and an exact 24-hour multiple would slip it by a day.

    A `served` override is a person's no-deploy rollback, so the step waits while one is set. A
    pointer moved under the override would serve the moment the override expires, in place of the
    model the person chose.
    """
    if interval_days <= 0:
        return AutoPromotion(model_version=None, reason="auto promotion is off (interval 0)")
    if held:
        return AutoPromotion(model_version=None, reason="auto promotion is held by the overrides payload")
    if served_override is not None:
        return AutoPromotion(
            model_version=None, reason=f"a served override names {served_override}; auto promotion waits for it"
        )
    promoted_at = pointer.get("promoted_at")
    if not promoted_at:
        return AutoPromotion(model_version=None, reason="served.json has no promoted_at")
    elapsed = (today - datetime.datetime.fromisoformat(promoted_at).date()).days
    if elapsed < interval_days:
        return AutoPromotion(
            model_version=None,
            reason=f"served model promoted {elapsed}d ago, interval {interval_days}d",
        )
    served_key, served_version = pointer["model_key"], pointer["model_version"]
    versions = sorted((v for v in decisions if served_version < v < partition_key), reverse=True)
    if not versions:
        return AutoPromotion(
            model_version=None,
            reason=f"no {pointer['model_name']} decision newer than {served_version} before dt={partition_key}",
        )
    passed_over: list[str] = []
    for version in versions:
        decision = decisions[version]
        if decision.get("incumbent_key") != served_key:
            passed_over.append(f"{version} graded against {decision.get('incumbent_key')}")
        elif not decision.get("would_promote"):
            passed_over.append(f"{version} {decision.get('reason')}")
        else:
            return AutoPromotion(
                model_version=version,
                reason=f"auto: newest {pointer['model_name']} version passing the gate, interval {interval_days}d",
            )
    return AutoPromotion(
        model_version=None, reason=f"no version passed the gate against {served_key}: {'; '.join(passed_over)}"
    )


@frozen
class RecipeGatePass:
    model_name: str
    # The largest delta among the heads the challenger won on, at the age each was judged at.
    winning_delta: float
    consecutive_days_met: int


def recipe_start(pointer: Mapping[str, Any]) -> str | None:
    """The `recipe_since` of `served.json`, or None when the pointer does not know when its recipe
    started to serve.

    The pointer does not know when it has no `recipe_since`, or when its value is earlier than
    `RECIPE_SINCE_RECORDED_FROM`. Its recipe then has served since before `served.json` recorded the
    start. `promoted_at` is never a substitute: every promotion within the recipe moves it.
    """
    since = pointer.get("recipe_since")
    if not since or datetime.datetime.fromisoformat(since) < RECIPE_SINCE_RECORDED_FROM:
        return None
    return since


def recipe_switch_refusal(
    pointer: Mapping[str, Any],
    *,
    today: datetime.date,
    interval_days: int,
    held: bool,
    served_override: str | None,
) -> str | None:
    """Why the daily publish must not switch recipe today, or None when it may.

    The cooldown counts from `recipe_start`, the moment the served recipe started to serve. When the
    pointer does not know that moment, the recipe has served since before `served.json` recorded it,
    so no `model_name` change is recent enough to start a cooldown.
    """
    if interval_days <= 0:
        return "auto promotion is off (interval 0)"
    if held:
        return "auto promotion is held by the overrides payload"
    if served_override is not None:
        return f"a served override names {served_override}; auto promotion waits for it"
    since = recipe_start(pointer)
    if since is None:
        return None
    elapsed = (today - datetime.datetime.fromisoformat(since).date()).days
    if elapsed < RECIPE_SWITCH_COOLDOWN_DAYS:
        return f"{pointer['model_name']} has served for {elapsed}d, cooldown {RECIPE_SWITCH_COOLDOWN_DAYS}d"
    return None


def _winning_delta(challenger: Mapping[str, Any]) -> float:
    decided = challenger.get("decided_age_days") or {}
    deltas = [
        float(read["delta"])
        for read in challenger.get("reads", [])
        if read.get("head") in challenger.get("winning_heads", [])
        and read.get("age_days") == decided.get(read.get("head"))
        and read.get("delta") is not None
    ]
    return max(deltas, default=0.0)


def gate_passes(
    promotable: Sequence[str], gate: Mapping[str, Any] | None, *, served_model_name: str
) -> tuple[list[RecipeGatePass], dict[str, str]]:
    """The listed recipes the gate record passed against the served recipe, and why each other listed
    recipe does not qualify.

    A pass already holds the gate's stability rule. A record against another served recipe says
    nothing about this one, so it qualifies no recipe.
    """
    listed = [name for name in promotable if name != served_model_name]
    if gate is None:
        return [], dict.fromkeys(listed, "no online gate record")
    if gate.get("served_model_name") != served_model_name:
        return [], dict.fromkeys(
            listed, f"the dt={gate.get('partition')} gate record grades against {gate.get('served_model_name')}"
        )
    challengers = {challenger.get("model_name"): challenger for challenger in gate.get("challengers", [])}
    passes: list[RecipeGatePass] = []
    refused: dict[str, str] = {}
    for name in listed:
        challenger = challengers.get(name)
        if challenger is None:
            refused[name] = f"not in the dt={gate.get('partition')} gate record"
        elif challenger.get("verdict") != GateVerdict.PASS:
            reasons = "; ".join(challenger.get("reasons") or ())
            refused[name] = f"gate verdict {challenger.get('verdict')} on dt={gate.get('partition')}: {reasons}"
        else:
            passes.append(
                RecipeGatePass(
                    model_name=name,
                    winning_delta=_winning_delta(challenger),
                    consecutive_days_met=int(challenger.get("consecutive_days_met") or 0),
                )
            )
    return passes, refused


def skip_rates(
    scores_by_day: Sequence[pd.DataFrame], recipes: Collection[str], *, served_model_name: str
) -> dict[str, float | None]:
    """The share of the newborn reports the served recipe scored that each recipe did not score, over
    the given days of `inbox_ranking_served_scores`. None when the served recipe scored no report.

    The scores hold only scored rows, so a report a recipe skipped, and a day the manifest did not
    name the recipe, are both missing rows of that recipe.
    """
    served_reports = 0
    covered = dict.fromkeys(recipes, 0)
    for scores in scores_by_day:
        served = set(scores.loc[scores["model_name"] == served_model_name, "report_id"])
        served_reports += len(served)
        for recipe in recipes:
            covered[recipe] += len(served & set(scores.loc[scores["model_name"] == recipe, "report_id"]))
    return {
        recipe: (served_reports - covered[recipe]) / served_reports if served_reports else None for recipe in recipes
    }


def recipe_switch_order(
    passes: Sequence[RecipeGatePass], rates: Mapping[str, float | None]
) -> tuple[list[RecipeGatePass], dict[str, str]]:
    """The passing recipes within the skip-rate limit, largest winning delta first, and why each
    other passing recipe does not qualify."""
    kept: list[RecipeGatePass] = []
    refused: dict[str, str] = {}
    for gate_pass in passes:
        rate = rates.get(gate_pass.model_name)
        if rate is None:
            refused[gate_pass.model_name] = f"no served scores in the last {SKIP_RATE_WINDOW_DAYS}d"
        elif rate > MAX_SWITCH_SKIP_RATE:
            refused[gate_pass.model_name] = (
                f"skip rate {rate:.1%} over {SKIP_RATE_WINDOW_DAYS}d, limit {MAX_SWITCH_SKIP_RATE:.0%}"
            )
        else:
            kept.append(gate_pass)
    return sorted(kept, key=lambda gate_pass: gate_pass.winning_delta, reverse=True), refused
