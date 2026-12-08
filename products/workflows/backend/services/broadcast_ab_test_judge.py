"""Ends each broadcast A/B pilot, judges it at its deadline, and releases the held members to the decided arm."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Final, cast
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

import structlog
import posthoganalytics

from posthog.schema import CachedExperimentQueryResponse, ExperimentQuery, ExperimentQueryResponse, ProductKey

from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team, User
from posthog.plugins.plugin_server_api import resume_hog_flow_batch_job

from products.workflows.backend.facade.contracts import BroadcastABTestArm, BroadcastABTestResults
from products.workflows.backend.facade.enums import (
    HogFlowABTestDecidedArm,
    HogFlowABTestDecisionReason,
    HogFlowBatchJobState,
)
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.ab_tests import AB_TESTS_FLAG, broadcast_deadline_hours
from products.workflows.backend.services.batch_jobs import set_batch_job_status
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
    # Whether the test arm is worse than control on a bounce or complaint metric.
    test_worse_on_a_guardrail: bool

    @property
    def leader(self) -> HogFlowABTestDecidedArm:
        chance = self.test_chance_to_win
        if chance is not None and chance >= LEADER_CHANCE and not self.test_worse_on_a_guardrail:
            return HogFlowABTestDecidedArm.TEST
        return HogFlowABTestDecidedArm.CONTROL


def read_ab_test(
    team: Team, experiment_id: int, execution_mode: ExecutionMode = ExecutionMode.CALCULATE_BLOCKING_ALWAYS
) -> ABTestRead:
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
        ).run(execution_mode=execution_mode)
        assert isinstance(response, ExperimentQueryResponse | CachedExperimentQueryResponse)
        return response

    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.AB_TEST_AUTOSHIP, team_id=team.id):
        primary = run(experiment.metrics[0])
        guardrails = [run(metric) for metric in experiment.metrics_secondary or []]
    control, test = primary.baseline, (primary.variant_results or [None])[0]
    # Control must be the baseline, or the chance below would be control's to beat the test arm.
    if control is None or test is None or control.key != "control":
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
        test_worse_on_a_guardrail=any(_worse_on(guardrail) for guardrail in guardrails),
    )


def _rate(arm: Any) -> float:
    return arm.sum / arm.number_of_samples if arm.number_of_samples else 0.0


def _worse_on(guardrail: ExperimentQueryResponse | CachedExperimentQueryResponse) -> bool:
    control, test = guardrail.baseline, (guardrail.variant_results or [None])[0]
    if control is None or test is None:
        return False
    # Experiments gives the chance that the test arm's rate is higher whatever the metric's goal, and a bounce or
    # complaint rate is one to keep low. With too few events for a chance, a higher rate is enough to hold back.
    chance = getattr(test, "chance_to_win", None)
    return chance >= LEADER_CHANCE if chance is not None else _rate(test) > _rate(control)


def read_broadcast_ab_test(
    *, team_id: int, hog_flow_id: str, batch_job_id: str, can_view_experiment: Callable[[int], bool]
) -> BroadcastABTestResults | None:
    """A send's results: frozen once judged, else a recent read. None for a send without an A/B test the caller can see."""
    try:
        UUID(batch_job_id)
    except ValueError:
        return None
    job = (
        HogFlowBatchJob.objects.filter(team_id=team_id, hog_flow_id=hog_flow_id, id=batch_job_id)
        .select_related("team")
        .first()
    )
    if job is None or not job.ab_test or not can_view_experiment(job.ab_test["experiment_id"]):
        return None
    decision = job.ab_test_decision or {}
    read: ABTestRead | None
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
            read = read_ab_test(
                job.team, job.ab_test["experiment_id"], ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
            )
        except Exception as error:
            capture_exception(error, {"team_id": team_id, "batch_job_id": batch_job_id})
            read = None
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
        control=BroadcastABTestArm(samples=read.control_samples, rate=read.control_rate) if read else None,
        test=BroadcastABTestArm(samples=read.test_samples, rate=read.test_rate) if read else None,
        lift=(read.test_rate - read.control_rate) / read.control_rate if read and read.control_rate else None,
        test_chance_to_win=read.test_chance_to_win if read else None,
        verdict=_verdict(job, read, decision),
    )


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _verdict(job: HogFlowBatchJob, read: ABTestRead | None, decision: dict[str, Any]) -> str:
    held = (job.ab_test or {}).get("mode") == "pilot" and not decision.get("released_at")
    if held and job.status == HogFlowBatchJobState.CANCELLED:
        return "The send was cancelled, so the rest of the audience gets no email."
    if held and job.status == HogFlowBatchJobState.FAILED:
        return "The rest of the audience couldn't be sent an email, so the send failed."
    if decision.get("arm") == "test":
        return "Variant B won, so the rest of the audience gets variant B."
    if decision.get("reason") == "judge_failed":
        return "The results couldn't be read in time, so the rest of the audience gets variant A."
    if decision.get("reason") == "tests_off":
        return "A/B tests were turned off, so the rest of the audience gets variant A."
    if decision.get("test_worse_on_a_guardrail"):
        return "Variant B had more bounces or complaints, so the rest of the audience gets variant A."
    if decision:
        return "Variant B didn't clearly win, so the rest of the audience gets variant A."
    if read is None:
        return "The results couldn't be read just now. Try again in a few minutes."
    chance = read.test_chance_to_win
    if not read.control_samples and not read.test_samples:
        return "No results yet."
    if read.test_worse_on_a_guardrail:
        return "Variant B has more bounces or complaints than variant A, so it can't win."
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


def _switched_off(team: Team) -> bool:
    # A flags lookup that fails answers None, which must not read as the rollback.
    organization_id = str(team.organization_id)
    return (
        posthoganalytics.feature_enabled(
            AB_TESTS_FLAG,
            str(team.uuid),
            groups={"organization": organization_id, "project": str(team.id)},
            group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
            send_feature_flag_events=False,
        )
        is False
    )


def _step(job: HogFlowBatchJob, now: datetime) -> None:
    ab_test = job.ab_test or {}
    decision = job.ab_test_decision
    unreleased = not (decision or {}).get("released_at")
    # Once a release was asked for, CDP may hold that arm, so a rollback would record one it never sends.
    rollback_open = unreleased and not (decision or {}).get("release_requested_at")
    if (
        rollback_open
        and (decision or {}).get("reason") != HogFlowABTestDecisionReason.TESTS_OFF
        and _switched_off(job.team)
    ):
        # Turning the flag off is the rollback, so a parked send releases control rather than waiting or a verdict.
        unchanged = Q(ab_test_decision=decision) if decision else Q(ab_test_decision__isnull=True)
        rollback = {
            "arm": HogFlowABTestDecidedArm.CONTROL,
            "reason": HogFlowABTestDecisionReason.TESTS_OFF,
            "decided_at": now.isoformat(),
        }
        _write_once(job, unchanged, ab_test_decision=rollback)
        return
    if decision is None and job.ab_test_pilot_ended_at is None:
        assert job.ab_test_pilot_enqueued_at is not None
        # The time limit comes first, so a settlement query that keeps failing can't hold the pilot open.
        if (
            now >= job.ab_test_pilot_enqueued_at + PILOT_SETTLE_LIMIT
            or fetch_batch_run_send_counts(
                team_id=job.team_id, batch_job_id=job.id, run_created_at=job.created_at, send_step_ids=frozenset()
            ).settled
        ):
            _write_once(job, Q(ab_test_pilot_ended_at__isnull=True), ab_test_pilot_ended_at=now)
        return
    if decision is None:
        assert job.ab_test_pilot_ended_at is not None
        deadline = job.ab_test_pilot_ended_at + timedelta(hours=broadcast_deadline_hours(ab_test))
        if now < deadline:
            return
        verdict = _judge(job, now, deadline)
        if verdict:
            _write_once(
                job, Q(ab_test_decision__isnull=True), ab_test_decision={**verdict, "decided_at": now.isoformat()}
            )
        return
    if unreleased:
        if not decision.get("release_requested_at"):
            requested = {**decision, "release_requested_at": now.isoformat()}
            if not _write_once(job, Q(ab_test_decision=decision), ab_test_decision=requested):
                return
            decision = requested
        try:
            response = resume_hog_flow_batch_job(
                job.team_id, str(job.hog_flow_id), str(job.id), release_arm=decision["arm"]
            )
            response.raise_for_status()
        except Exception:
            # A refusal, a timeout or a missing key all leave the held members parked, so each ends at the limit.
            decided_at = datetime.fromisoformat(decision["decided_at"]) if decision.get("decided_at") else now
            if now < decided_at + PILOT_SETTLE_LIMIT:
                raise
            outcome = "refused"
        else:
            outcome = response.json().get("outcome")
        if outcome not in ("resumed", "already_resumed"):
            # Nothing would send the held members, so the run ends failed.
            logger.error("broadcast_ab_test_release_lost", batch_job_id=str(job.id), outcome=outcome)
            set_batch_job_status(
                team_id=job.team_id, batch_job_id=job.id, status=HogFlowBatchJobState.FAILED, from_statuses=_OPEN_STATES
            )
            return
        released = {**decision, "released_at": now.isoformat()}
        _write_once(job, Q(ab_test_decision=decision), ab_test_decision=released)


def _judge(job: HogFlowBatchJob, now: datetime, deadline: datetime) -> dict[str, Any]:
    try:
        read = read_ab_test(job.team, cast(dict[str, Any], job.ab_test)["experiment_id"])
    except Exception as error:
        if now < deadline + JUDGE_GRACE:
            logger.warning("broadcast_ab_test_judge_retry", batch_job_id=str(job.id), error=type(error).__name__)
            return {}
        capture_exception(error, {"team_id": job.team_id, "batch_job_id": str(job.id)})
        _end_experiment(job, "inconclusive")
        return {"arm": HogFlowABTestDecidedArm.CONTROL, "reason": HogFlowABTestDecisionReason.JUDGE_FAILED}
    _end_experiment(job, "won" if read.leader == HogFlowABTestDecidedArm.TEST else "inconclusive")
    return {
        "arm": read.leader,
        "reason": HogFlowABTestDecisionReason.JUDGED,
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

    experiment = get_experiment(team=job.team, experiment_id=cast(dict[str, Any], job.ab_test)["experiment_id"])
    creator = User.objects.filter(id=experiment.created_by_id).first() if experiment else None
    if experiment is None or experiment.end_date is not None or creator is None:
        return
    try:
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
    except Exception as error:
        # An experiment someone moved back to draft, or ended at the same moment, must not hold the send.
        capture_exception(error, {"team_id": job.team_id, "batch_job_id": str(job.id)})


def _write_once(job: HogFlowBatchJob, unchanged: Q, **fields: Any) -> bool:
    # A cancel or a second sweep may have written first, and must win.
    return bool(HogFlowBatchJob.objects.filter(unchanged, pk=job.pk, status__in=_OPEN_STATES).update(**fields))
