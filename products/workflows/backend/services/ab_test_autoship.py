"""Ships the winner of each running workflow A/B test once its experiment's results are clear."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, Final

from django.core.cache import cache

import structlog
from rest_framework.exceptions import APIException, PermissionDenied

from posthog.schema import CachedExperimentQueryResponse, ExperimentQuery, ExperimentQueryResponse, ProductKey

from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_or_team_action
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team, User
from posthog.user_permissions import user_can_access_team

from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.ab_tests import AB_TEST_ACTION_TYPE, ab_test_metrics_hash, ab_tests_enabled

logger = structlog.get_logger(__name__)

CONTROL: Final = "control"
TEST: Final = "test"
# A test ships after 7 days with 100 exposures per variant, or early after 24 hours with 1,000.
FLOORS: Final = ((timedelta(days=7), 100), (timedelta(hours=24), 1000))
SPARSE_EVENTS: Final = 5
REFUSED_TIMEOUT: Final = int(timedelta(days=30).total_seconds())
WINDOW_UNITS: Final = {
    "second": timedelta(seconds=1),
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),
}


@frozen
class MetricResult:
    exposures: int
    significant: bool
    # Whether the test variant's rate is above control's.
    test_higher: bool
    # Whether a higher rate is worse, as for the bounces and complaints go-live adds with the goal "decrease".
    harm: bool = False


@frozen
class ShippedTest:
    flow: HogFlow
    experiment_id: int
    variant: str
    holdout: bool
    # Experiments refused the ship, so the creator has to ship it.
    refused: bool = False


def pick_winner(
    *, age: timedelta, window: timedelta, primary: MetricResult, guardrails: list[MetricResult]
) -> str | None:
    """The variant to ship, or None while a floor or the judging window isn't met, or a guardrail is worse."""
    if not any(age >= max(min_age, window) and primary.exposures >= floor for min_age, floor in FLOORS):
        return None
    if not primary.significant:
        return None
    test_wins = primary.test_higher != primary.harm
    # The winner is worse on a guardrail when it moves the rate the wrong way for that metric's goal.
    if any(
        guardrail.significant and (guardrail.test_higher == test_wins) == guardrail.harm for guardrail in guardrails
    ):
        return None
    return TEST if test_wins else CONTROL


def autoship_workflow_ab_tests(now: datetime) -> Iterator[ShippedTest]:
    """Ship every clear winner among the live workflows' A/B tests, and yield each workflow, experiment and variant as it ships."""
    enabled: dict[int, bool] = {}
    flows = HogFlow.objects.filter(
        status=HogFlow.State.ACTIVE, actions__contains=[{"type": AB_TEST_ACTION_TYPE}]
    ).select_related("team")
    for flow in flows:
        if flow.team_id not in enabled:
            enabled[flow.team_id] = ab_tests_enabled(flow.team)
        if not enabled[flow.team_id]:
            continue
        for step in flow.actions:
            config = step.get("config") or {}
            experiment_id = config.get("experiment_id")
            if step.get("type") != AB_TEST_ACTION_TYPE or not experiment_id:
                continue
            holdout = bool(config.get("holdout"))
            if cache.get(_refused_key(experiment_id)):
                continue
            try:
                with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.AB_TEST_AUTOSHIP, team_id=flow.team_id):
                    result = _autoship(flow, experiment_id, holdout, config.get("metrics_hash"), now)
            except Exception as error:
                # The test keeps its split until a later run ships it, so error tracking is where a stuck one shows.
                capture_exception(
                    error,
                    {
                        "team_id": flow.team_id,
                        "hog_flow_id": str(flow.id),
                        "step_id": step.get("id"),
                        "experiment_id": experiment_id,
                    },
                )
                continue
            if result:
                yield result


def _refused_key(experiment_id: int) -> str:
    return f"workflow_ab_test_autoship_refused:{experiment_id}"


def _autoship(
    flow: HogFlow, experiment_id: int, holdout: bool, metrics_hash: str | None, now: datetime
) -> ShippedTest | None:
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade.experiments import get_experiment  # noqa: PLC0415
    from products.experiments.backend.facade.lifecycle import ship_variant  # noqa: PLC0415

    experiment = get_experiment(team=flow.team, experiment_id=experiment_id)
    if (
        experiment is None
        or experiment.status != "running"
        or not experiment.metrics
        or not experiment.start_date
        or experiment.created_by_id is None
    ):
        return None
    metric, secondary = experiment.metrics[0], experiment.metrics_secondary or []
    age, window = now - experiment.start_date, _judging_window(metric)
    # No floor passes before the youngest one, so skip the queries until then.
    if age < max(min(min_age for min_age, _ in FLOORS), window):
        return None

    def judge(fresh: bool) -> str | None:
        primary = _result(flow.team, experiment_id, metric, fresh)
        variant = pick_winner(age=age, window=window, primary=primary, guardrails=[])
        # A holdout sends no email, so its bounces and complaints say nothing about the email.
        if variant and not holdout and secondary:
            guardrails = [
                _result(flow.team, experiment_id, guardrail_metric, fresh, guardrail=True)
                for guardrail_metric in secondary
            ]
            variant = pick_winner(age=age, window=window, primary=primary, guardrails=guardrails)
        return variant

    # The runner serves results up to a day old, so a cached winner is confirmed on fresh results before it ships.
    variant = judge(fresh=False)
    # A fresh read that names the other arm is no confirmation.
    if variant is None or judge(fresh=True) != variant:
        return None
    # A person may have stopped the test while the queries ran, and shipping would overwrite their choice.
    current = get_experiment(team=flow.team, experiment_id=experiment_id)
    if current is None or current.status != "running":
        return None
    creator = User.objects.filter(id=experiment.created_by_id, is_active=True).first()
    refused = False
    try:
        # Experiments checks only the flag's access, which a creator keeps after losing the project.
        if creator is None or not user_can_access_team(creator, flow.team):
            raise PermissionDenied()
        # Someone who edits the metrics would ship as the creator on a test the creator didn't define.
        if ab_test_metrics_hash(current.metrics or [], current.metrics_secondary or []) != metrics_hash:
            raise PermissionDenied()
        ship_variant(
            team=flow.team,
            user=creator,
            experiment_id=experiment_id,
            variant_key=variant,
            release_to_everyone=True,
            conclusion="won" if variant == TEST else "lost",
            conclusion_comment="Shipped automatically by the workflow's A/B test.",
            open_cleanup_pr=False,
            repository=None,
            set_repository_as_team_default=False,
            request_context={"request": None},
        )
    except Exception as error:
        # Experiments refuses a ship for lost flag access or an approval policy, which won't clear by itself,
        # so the job stops and the creator ships it. Approvals has no facade to import its exceptions from.
        refused = (isinstance(error, APIException) and error.status_code < 500) or type(error).__name__ in {
            "ApprovalRequired",
            "PolicyConflict",
        }
        if not refused:
            raise
        # The notice is idempotent, so an evicted key costs only one more try.
        cache.set(_refused_key(experiment_id), True, timeout=REFUSED_TIMEOUT)
        logger.warning(
            "workflow_ab_test_autoship_refused",
            team_id=flow.team_id,
            hog_flow_id=str(flow.id),
            experiment_id=experiment_id,
            error=type(error).__name__,
        )
    else:
        logger.info("workflow_ab_test_shipped", team_id=flow.team_id, experiment_id=experiment_id, variant=variant)
    # The ship already happened, so a failed analytics event must not cost the creator their notice.
    try:
        report_user_or_team_action(
            "workflow ab test shipped",
            {
                "workflow_id": str(flow.id),
                "experiment_id": experiment_id,
                "variant": variant,
                "holdout": holdout,
                "refused": refused,
                "days_running": age.days,
            },
            user=creator,
            team=flow.team,
            organization=flow.team.organization,
        )
    except Exception:
        logger.exception("workflow_ab_test_shipped_report_failed", team_id=flow.team_id, experiment_id=experiment_id)
    return ShippedTest(flow=flow, experiment_id=experiment_id, variant=variant, holdout=holdout, refused=refused)


def _result(
    team: Team, experiment_id: int, metric: dict[str, Any], fresh: bool, guardrail: bool = False
) -> MetricResult:
    from products.experiments.backend.facade.queries import ExperimentQueryRunner  # noqa: PLC0415

    query = ExperimentQuery(experiment_id=experiment_id, metric=metric)
    response = ExperimentQueryRunner(query=query, team=team).run(
        execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS
        if fresh
        else ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
    )
    assert isinstance(response, ExperimentQueryResponse | CachedExperimentQueryResponse)
    baseline = response.baseline
    compared = response.variant_results[0] if response.variant_results else None
    if baseline is None or compared is None or {baseline.key, compared.key} != {CONTROL, TEST}:
        return MetricResult(exposures=0, significant=False, test_higher=False)
    interval = getattr(compared, "credible_interval", None) or getattr(compared, "confidence_interval", None)
    exposures = min(baseline.number_of_samples, compared.number_of_samples)
    harm = metric.get("goal") == "decrease"
    if interval is None and guardrail:
        # Experiments skips inference when an arm has under 5 events, as rare harms usually do, so the job
        # counts a difference once the higher arm has that many.
        rates = {
            arm.key: arm.sum / arm.number_of_samples if arm.number_of_samples else 0 for arm in (baseline, compared)
        }
        higher = max((baseline, compared), key=lambda arm: rates[arm.key])
        if rates[CONTROL] != rates[TEST] and higher.sum >= SPARSE_EVENTS:
            return MetricResult(exposures=exposures, significant=True, test_higher=higher.key == TEST, harm=harm)
    # The interval is the compared arm's lift over the baseline, which an editor can set to either arm. A Bayesian
    # result is significant at a 95% chance to win, before its 95% interval clears zero, so its middle gives the direction.
    lift = sum(interval) / 2 if interval else 0
    return MetricResult(
        exposures=exposures,
        significant=bool(compared.significant and interval),
        test_higher=lift > 0 if compared.key == TEST else lift < 0,
        harm=harm,
    )


def _judging_window(metric: dict[str, Any]) -> timedelta:
    # Going live sets the primary metric's conversion window to the judging window: the longer branch's waits plus the goal window.
    unit = WINDOW_UNITS.get(metric.get("conversion_window_unit") or "day", timedelta())
    return (metric.get("conversion_window") or 0) * unit
