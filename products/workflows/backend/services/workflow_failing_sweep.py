"""Finds workflows whose runs keep failing and reports each one to the messaging failure notices."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from prometheus_client import Counter

from posthog.schema import ProductKey

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.instance_setting import get_instance_setting
from posthog.utils import absolute_uri

from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import HogFlowState, MessagingFailureKind
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.messaging_notices import MessagingNoticeEpisode
from products.workflows.backend.services.batch_run_outcome import RUN_LEVEL_INSTANCE_ID
from products.workflows.backend.services.messaging_failure_notices import SWEEP_ENABLED_SETTING, report_failure

logger = structlog.get_logger(__name__)

SKIPPED = Counter(
    "workflows_messaging_failure_sweep_skipped_total",
    "Workflows the failure sweep could not report: `malformed_flow_id` metric rows, and `report_failed` reports.",
    labelnames=["kind"],
)

WINDOW = timedelta(hours=24)
MIN_FAILED_RUNS = 10
MIN_FAILED_SHARE = 0.5
# An open episode closes only well below the bar, so a workflow hovering at it does not notify at each crossing.
RECOVERED_BELOW_RUNS = MIN_FAILED_RUNS // 2
RECOVERED_BELOW_SHARE = MIN_FAILED_SHARE / 2
# A step joins the signature once it holds this share of the failed runs, so one stray step
# failure does not change the signature and notify again.
MIN_STEP_SHARE = 0.1


@frozen
class FlowRuns:
    team_id: int
    flow_id: str
    failed: int
    total: int


@frozen
class SweepResult:
    failing: int
    recovered: int


def sweep_failing_workflows(now: datetime) -> SweepResult:
    if not get_instance_setting(SWEEP_ENABLED_SETTING):
        return SweepResult(failing=0, recovered=0)
    # Metrics are hourly, so the window is the last 24 complete hours.
    until = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    window = (until - WINDOW, until)
    candidates: dict[tuple[int, str], FlowRuns] = {}
    for runs in _fetch_flows_over_failed_runs(window):
        if _is_uuid(runs.flow_id):
            candidates[(runs.team_id, runs.flow_id)] = runs
        else:
            # The workflow lookup would reject the whole batch, so one bad metric row would stop every team's sweep.
            SKIPPED.labels(kind="malformed_flow_id").inc()
            logger.error("messaging_failure_sweep_malformed_flow_id", team_id=runs.team_id, flow_id=runs.flow_id)
    # The sweep covers every team; each workflow counts only under the team its metrics came from, by the pair key.
    flows = {
        (flow.team_id, str(flow.id)): flow
        # nosemgrep: idor-lookup-without-team -- the team_id__in filter and the pair key scope each row to its team.
        for flow in HogFlow.objects.filter(
            team_id__in={team_id for team_id, _ in candidates},
            id__in={flow_id for _, flow_id in candidates},
            status=HogFlowState.ACTIVE,
        ).only("id", "team_id", "name", "created_by_id", "actions", "edges")
    }
    live = {key: runs for key, runs in candidates.items() if key in flows}
    failing = {key: runs for key, runs in live.items() if is_failing(runs)}
    failing_steps = _fetch_failing_steps(window, failing) if failing else {}

    unreported = 0
    for key, runs in failing.items():
        try:
            _report(flows[key], runs, failing_steps.get(key, {}), now)
        except Exception:
            # One workflow's failed report must not hold back the others or the recoveries.
            unreported += 1
            SKIPPED.labels(kind="report_failed").inc()
            capture_exception()
            logger.exception("messaging_failure_sweep_report_failed", team_id=runs.team_id, flow_id=runs.flow_id)

    # Episodes live on the project's main team, while a flow can run in a child environment.
    still_failing_ids = {runs.flow_id for runs in live.values() if is_still_failing(runs)}
    # One statement, so an episode a newer sweep opened or notified after this one started is never closed here. The
    # close is dated by this sweep's start, so a newer sweep's failure report still outranks it.
    recovered = (
        MessagingNoticeEpisode.objects.unscoped()
        .filter(kind=MessagingFailureKind.WORKFLOW_FAILING, closed_at__isnull=True, opened_at__lt=now)
        .exclude(resource_id__in=still_failing_ids)
        .exclude(last_notified_at__gte=now)
        .update(closed_at=now)
    )
    if unreported:
        # Fails the task, so the error alerting sees workflows that go unreported.
        raise SweepReportsFailed(f"{unreported} of {len(failing)} failing workflows were not reported")
    return SweepResult(failing=len(failing), recovered=recovered)


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


class SweepReportsFailed(Exception):
    pass


def _report(flow: HogFlow, runs: FlowRuns, failed_by_step: dict[str, int], observed_at: datetime) -> None:
    report_failure(
        MessagingFailure(
            team_id=runs.team_id,
            kind=MessagingFailureKind.WORKFLOW_FAILING,
            resource_id=runs.flow_id,
            resource_name=flow.name or "",
            signature=failure_signature(_without_tolerated_steps(flow, failed_by_step), runs.failed),
            failed=runs.failed,
            total=runs.total,
            window_hours=int(WINDOW.total_seconds() // 3600),
            fix_url=absolute_uri(f"/project/{runs.team_id}/workflows/{runs.flow_id}/invocations"),
            creator_user_id=flow.created_by_id,
            observed_at=observed_at,
        )
    )


def is_failing(runs: FlowRuns) -> bool:
    return runs.failed >= MIN_FAILED_RUNS and runs.failed >= MIN_FAILED_SHARE * runs.total


def is_still_failing(runs: FlowRuns) -> bool:
    return runs.failed >= RECOVERED_BELOW_RUNS and runs.failed >= RECOVERED_BELOW_SHARE * runs.total


def failure_signature(failed_by_step: dict[str, int], failed_runs: int) -> str:
    return ",".join(sorted(step for step, failed in failed_by_step.items() if failed >= MIN_STEP_SHARE * failed_runs))


_STEP_TYPES_WHOSE_ERROR_CAN_END_A_RUN_ANYWAY = frozenset(
    {"delay", "wait_until_time_window", "conditional_branch", "wait_until_condition"}
)


def _without_tolerated_steps(flow: HogFlow, failed_by_step: dict[str, int]) -> dict[str, int]:
    # The executor records a step's `failed` metric even when the run continues past the error and succeeds. Such a
    # step never explains a failed run, so it must not change the signature and send another notice.
    edges = flow.edges if isinstance(flow.edges, list) else []
    actions = flow.actions if isinstance(flow.actions, list) else []
    continues_from = {edge.get("from") for edge in edges if isinstance(edge, dict) and edge.get("type") == "continue"}
    tolerated = {
        action.get("id")
        for action in actions
        if isinstance(action, dict)
        and action.get("on_error") != "abort"
        and action.get("type") not in _STEP_TYPES_WHOSE_ERROR_CAN_END_A_RUN_ANYWAY
        and action.get("id") in continues_from
    }
    return {step: failed for step, failed in failed_by_step.items() if step not in tolerated}


def _fetch_flows_over_failed_runs(window: tuple[datetime, datetime]) -> list[FlowRuns]:
    # Run-level rows only: a step row counts each failing step, so one run could count twice.
    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.MESSAGING_FAILURE_NOTICES):
        rows: Any = sync_execute(
            """
            SELECT team_id, app_source_id, sumIf(count, metric_name = 'failed') AS failed, sum(count) AS total
            FROM app_metrics2
            WHERE app_source = 'hog_flow'
              AND instance_id = %(run_level)s
              AND metric_name IN ('succeeded', 'failed')
              AND toStartOfHour(timestamp) >= toDateTime64(%(since)s, 6)
              AND toStartOfHour(timestamp) < toDateTime64(%(until)s, 6)
            GROUP BY team_id, app_source_id
            HAVING failed >= %(min_failed)s
            """,
            {
                "run_level": RUN_LEVEL_INSTANCE_ID,
                "since": window[0].strftime("%Y-%m-%dT%H:%M:%S"),
                "until": window[1].strftime("%Y-%m-%dT%H:%M:%S"),
                "min_failed": RECOVERED_BELOW_RUNS,
            },
            workload=Workload.OFFLINE,
        )
    return [FlowRuns(team_id=int(row[0]), flow_id=str(row[1]), failed=int(row[2]), total=int(row[3])) for row in rows]


def _fetch_failing_steps(
    window: tuple[datetime, datetime], flows: dict[tuple[int, str], FlowRuns]
) -> dict[tuple[int, str], dict[str, int]]:
    with tags_context(product=ProductKey.WORKFLOWS, feature=Feature.MESSAGING_FAILURE_NOTICES):
        rows: Any = sync_execute(
            """
            SELECT team_id, app_source_id, instance_id, sum(count) AS failed
            FROM app_metrics2
            WHERE app_source = 'hog_flow'
              AND team_id IN %(team_ids)s
              AND app_source_id IN %(flow_ids)s
              AND instance_id != %(run_level)s
              AND metric_name = 'failed'
              AND toStartOfHour(timestamp) >= toDateTime64(%(since)s, 6)
              AND toStartOfHour(timestamp) < toDateTime64(%(until)s, 6)
            GROUP BY team_id, app_source_id, instance_id
            """,
            {
                "team_ids": sorted({team_id for team_id, _ in flows}),
                "flow_ids": sorted({flow_id for _, flow_id in flows}),
                "run_level": RUN_LEVEL_INSTANCE_ID,
                "since": window[0].strftime("%Y-%m-%dT%H:%M:%S"),
                "until": window[1].strftime("%Y-%m-%dT%H:%M:%S"),
            },
            workload=Workload.OFFLINE,
        )
    steps: dict[tuple[int, str], dict[str, int]] = {}
    for team_id, flow_id, step_id, failed in rows:
        key = (int(team_id), str(flow_id))
        if key in flows:
            steps.setdefault(key, {})[str(step_id)] = int(failed)
    return steps
