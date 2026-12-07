"""Ends each broadcast A/B pilot, judges it at its deadline, and releases the held members to the decided arm."""

from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

import structlog

from posthog.schema import CachedExperimentQueryResponse, ExperimentQuery, ExperimentQueryResponse, ProductKey

from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team, User
from posthog.plugins.plugin_server_api import resume_hog_flow_batch_job

from products.workflows.backend.facade.contracts import BroadcastABTestArm, BroadcastABTestResults
from products.workflows.backend.facade.enums import HogFlowBatchJobState
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.ab_tests import ab_tests_enabled, broadcast_deadline_hours
from products.workflows.backend.services.batch_run_outcome import fetch_batch_run_send_counts

logger = structlog.get_logger(__name__)

# A pilot whose runs never all report an end counts as ended this long after its last enqueue.
PILOT_SETTLE_LIMIT: Final = timedelta(hours=24)
# A judge that keeps failing gives up this long after the deadline and releases control.
JUDGE_GRACE: Final = timedelta(hours=1)
LEADER_CHANCE: Final = 0.9
_OPEN_STATES: Final = (HogFlowBatchJobState.WAITING, HogFlowBatchJobState.QUEUED, HogFlowBatchJobState.ACTIVE)


@frozen
class ABTestRead:
    """One read of a broadcast A/B test's experiment."""

    control_samples: int
    control_rate: float
    test_samples: int
    test_rate: float
    # The test arm's chance to beat control on the primary metric, or None before Experiments can say.
    test_chance_to_win: float | None
    # Whether the test arm is worse than control on a bounce or complaint metric, at the leader threshold.
    test_worse_on_a_guardrail: bool

    @property
    def leader(self) -> str:
        chance = self.test_chance_to_win
        if chance is not None and chance >= LEADER_CHANCE and not self.test_worse_on_a_guardrail:
            return "test"
        return "control"


def read_ab_test(team: Team, experiment_id: int) -> ABTestRead:
    """A fresh read of the test, for the judge and for a split send's results."""
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade.experiments import get_experiment  # noqa: PLC0415
    from products.experiments.backend.facade.queries import ExperimentQueryRunner  # noqa: PLC0415

    experiment = get_experiment(team=team, experiment_id=experiment_id)
    if experiment is None or not experiment.metrics:
        raise ValueError(f"Experiment {experiment_id} has no metrics to judge")

    def run(metric: dict[str, Any]) -> ExperimentQueryResponse | CachedExperimentQueryResponse:
        response = ExperimentQueryRunner(
            query=ExperimentQuery(experiment_id=experiment_id, metric=metric), team=team
        ).run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        assert isinstance(response, ExperimentQueryResponse | CachedExperimentQueryResponse)
        return response

    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.AB_TEST_AUTOSHIP, team_id=team.id):
        primary = run(experiment.metrics[0])
        guardrails = [run(metric) for metric in experiment.metrics_secondary or []]
    control, test = primary.baseline, (primary.variant_results or [None])[0]
    if control is None or test is None:
        return ABTestRead(
            control_samples=0,
            control_rate=0.0,
            test_samples=0,
            test_rate=0.0,
            test_chance_to_win=None,
            test_worse_on_a_guardrail=False,
        )
    return ABTestRead(
        control_samples=control.number_of_samples,
        control_rate=control.sum / control.number_of_samples if control.number_of_samples else 0.0,
        test_samples=test.number_of_samples,
        test_rate=test.sum / test.number_of_samples if test.number_of_samples else 0.0,
        test_chance_to_win=getattr(test, "chance_to_win", None),
        # A guardrail's goal is to decrease, so its chance to win is the chance the test arm's rate is lower.
        test_worse_on_a_guardrail=any(
            (chance := getattr((guardrail.variant_results or [None])[0], "chance_to_win", None)) is not None
            and chance <= 1 - LEADER_CHANCE
            for guardrail in guardrails
        ),
    )


def read_broadcast_ab_test(*, team_id: int, hog_flow_id: str, batch_job_id: str) -> BroadcastABTestResults | None:
    """A send's results: frozen once judged, else a fresh read. None for a send without an A/B test."""
    try:
        UUID(batch_job_id)
    except ValueError:
        return None
    job = (
        HogFlowBatchJob.objects.filter(team_id=team_id, hog_flow_id=hog_flow_id, id=batch_job_id)
        .select_related("team")
        .first()
    )
    if job is None or not job.ab_test:
        return None
    decision = job.ab_test_decision or {}
    read_failed = False
    if "samples" in decision:
        read = ABTestRead(
            control_samples=decision["samples"]["control"],
            control_rate=decision["rates"]["control"],
            test_samples=decision["samples"]["test"],
            test_rate=decision["rates"]["test"],
            test_chance_to_win=decision.get("test_chance_to_win"),
            test_worse_on_a_guardrail=bool(decision.get("test_worse_on_a_guardrail")),
        )
    else:
        try:
            read = read_ab_test(job.team, job.ab_test["experiment_id"])
        except Exception as error:
            capture_exception(error, {"team_id": team_id, "batch_job_id": batch_job_id})
            read_failed = True
            read = ABTestRead(
                control_samples=0,
                control_rate=0.0,
                test_samples=0,
                test_rate=0.0,
                test_chance_to_win=None,
                test_worse_on_a_guardrail=False,
            )
    deadline_hours = broadcast_deadline_hours(job.ab_test)
    ended = job.ab_test_pilot_ended_at
    return BroadcastABTestResults(
        mode=job.ab_test.get("mode") or "split",
        metric=job.ab_test.get("metric") or "clicks",
        deadline_hours=deadline_hours,
        experiment_id=job.ab_test["experiment_id"],
        pilot_ended_at=ended,
        deadline=ended + timedelta(hours=deadline_hours) if ended else None,
        decided_arm=decision.get("arm"),
        decision_reason=decision.get("reason"),
        decided_at=_parse_time(decision.get("decided_at")),
        released_at=_parse_time(decision.get("released_at")),
        control=BroadcastABTestArm(samples=read.control_samples, rate=read.control_rate),
        test=BroadcastABTestArm(samples=read.test_samples, rate=read.test_rate),
        lift=(read.test_rate - read.control_rate) / read.control_rate if read.control_rate else None,
        test_chance_to_win=read.test_chance_to_win,
        verdict=_verdict(read, decision, read_failed),
    )


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _verdict(read: ABTestRead, decision: dict[str, Any], read_failed: bool) -> str:
    if decision.get("arm") == "test":
        return "Variant B won, so the rest of the audience gets variant B."
    if decision.get("reason") == "judge_failed":
        return "The results couldn't be read in time, so the rest of the audience gets variant A."
    if decision.get("reason") == "tests_off":
        return "A/B tests were turned off, so the rest of the audience gets variant A."
    if decision:
        return "Variant B didn't clearly win, so the rest of the audience gets variant A."
    if read_failed:
        return "The results couldn't be read just now. Try again in a few minutes."
    chance = read.test_chance_to_win
    if not read.control_samples and not read.test_samples:
        return "No results yet."
    if chance is None:
        return "Too early to tell which variant does better."
    if chance >= LEADER_CHANCE:
        return f"Variant B is ahead, with a {chance:.0%} chance to beat variant A."
    if chance <= 1 - LEADER_CHANCE:
        return f"Variant A is ahead, with a {1 - chance:.0%} chance to beat variant B."
    return f"No clear winner yet: variant B has a {chance:.0%} chance to beat variant A."


def record_pilot_enqueued(*, team_id: int, batch_job_id: str) -> None:
    HogFlowBatchJob.objects.filter(
        team_id=team_id, id=batch_job_id, status__in=_OPEN_STATES, ab_test_pilot_enqueued_at__isnull=True
    ).update(ab_test_pilot_enqueued_at=timezone.now())


def sweep_broadcast_ab_tests(now: datetime) -> None:
    """Move every parked pilot one step on: end its pilot, judge it, or release it. Safe to run any number of times."""
    jobs = HogFlowBatchJob.objects.filter(
        status__in=_OPEN_STATES, ab_test_pilot_enqueued_at__isnull=False
    ).select_related("team")
    for job in jobs:
        try:
            _step(job, now)
        except Exception as error:
            capture_exception(error, {"team_id": job.team_id, "batch_job_id": str(job.id)})


def _step(job: HogFlowBatchJob, now: datetime) -> None:
    ab_test = job.ab_test or {}
    if job.ab_test_pilot_ended_at is None:
        settled = fetch_batch_run_send_counts(
            team_id=job.team_id, batch_job_id=job.id, run_created_at=job.created_at, send_step_ids=frozenset()
        ).settled
        assert job.ab_test_pilot_enqueued_at is not None
        if settled or now >= job.ab_test_pilot_enqueued_at + PILOT_SETTLE_LIMIT:
            _write_once(job, Q(ab_test_pilot_ended_at__isnull=True), ab_test_pilot_ended_at=now)
        return
    deadline = job.ab_test_pilot_ended_at + timedelta(hours=ab_test.get("deadline_hours") or 24)
    if job.ab_test_decision is None:
        if not ab_tests_enabled(job.team):
            # Turning the flag off is the rollback, so a parked send releases control rather than waiting.
            decision: dict[str, Any] = {"arm": "control", "reason": "tests_off"}
        elif now < deadline:
            return
        else:
            decision = _judge(job, now, deadline)
        if decision:
            _write_once(
                job, Q(ab_test_decision__isnull=True), ab_test_decision={**decision, "decided_at": now.isoformat()}
            )
        return
    if not job.ab_test_decision.get("released_at"):
        response = resume_hog_flow_batch_job(
            job.team_id, str(job.hog_flow_id), str(job.id), release_arm=job.ab_test_decision["arm"]
        )
        response.raise_for_status()
        released = {**job.ab_test_decision, "released_at": now.isoformat()}
        _write_once(job, Q(ab_test_decision=job.ab_test_decision), ab_test_decision=released)


def _judge(job: HogFlowBatchJob, now: datetime, deadline: datetime) -> dict[str, Any]:
    try:
        read = read_ab_test(job.team, job.ab_test["experiment_id"])
    except Exception as error:
        if now < deadline + JUDGE_GRACE:
            logger.warning("broadcast_ab_test_judge_retry", batch_job_id=str(job.id), error=type(error).__name__)
            return {}
        capture_exception(error, {"team_id": job.team_id, "batch_job_id": str(job.id)})
        return {"arm": "control", "reason": "judge_failed"}
    _end_experiment(job, "won" if read.leader == "test" else "inconclusive")
    return {
        "arm": read.leader,
        "reason": "judged",
        "test_chance_to_win": read.test_chance_to_win,
        "test_worse_on_a_guardrail": read.test_worse_on_a_guardrail,
        "samples": {"control": read.control_samples, "test": read.test_samples},
        "rates": {"control": read.control_rate, "test": read.test_rate},
    }


def end_cancelled_ab_test(*, team_id: int, batch_job_id: str) -> None:
    job = HogFlowBatchJob.objects.filter(team_id=team_id, id=batch_job_id).select_related("team").first()
    if job and job.ab_test:
        _end_experiment(job, "stopped_early")


def _end_experiment(job: HogFlowBatchJob, conclusion: str) -> None:
    from products.experiments.backend.facade.experiments import get_experiment  # noqa: PLC0415
    from products.experiments.backend.facade.lifecycle import end_experiment  # noqa: PLC0415

    experiment = get_experiment(team=job.team, experiment_id=job.ab_test["experiment_id"])
    creator = experiment and User.objects.filter(id=experiment.created_by_id).first()
    if experiment is None or experiment.end_date is not None or creator is None:
        return
    end_experiment(
        team=job.team,
        user=creator,
        experiment_id=experiment.id,
        conclusion=conclusion,
        conclusion_comment="Ended by the broadcast's A/B test.",
        open_cleanup_pr=False,
        repository=None,
        set_repository_as_team_default=False,
        request_context={"request": None},
    )


def _write_once(job: HogFlowBatchJob, unchanged: Q, **fields: Any) -> None:
    # A cancel or a second sweep may have written first, and must win.
    HogFlowBatchJob.objects.filter(unchanged, pk=job.pk, status__in=_OPEN_STATES).update(**fields)
