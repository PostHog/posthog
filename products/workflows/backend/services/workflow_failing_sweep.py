"""Finds workflows whose runs keep failing and reports each one to the messaging failure notices."""

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from posthog.schema import ProductKey

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.utils import absolute_uri

from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import HogFlowState, MessagingFailureKind
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.messaging_notices import MessagingNoticeEpisode
from products.workflows.backend.services.batch_run_outcome import RUN_LEVEL_INSTANCE_ID
from products.workflows.backend.services.messaging_failure_notices import report_failure, report_recovered

logger = structlog.get_logger(__name__)

WINDOW = timedelta(hours=24)
MIN_FAILED_RUNS = 10
MIN_FAILED_SHARE = 0.5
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
    since = (now - WINDOW).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    candidates = {(runs.team_id, runs.flow_id): runs for runs in _fetch_flows_over_failed_runs(since)}
    flows = {
        (flow.team_id, str(flow.id)): flow
        for flow in HogFlow.objects.filter(
            team_id__in={team_id for team_id, _ in candidates},
            id__in={flow_id for _, flow_id in candidates},
            status=HogFlowState.ACTIVE,
        ).only("id", "team_id", "name", "created_by_id")
    }
    failing = {key: runs for key, runs in candidates.items() if key in flows and is_failing(runs)}
    failing_steps = _fetch_failing_steps(since, failing) if failing else {}

    for (team_id, flow_id), runs in failing.items():
        flow = flows[(team_id, flow_id)]
        report_failure(
            MessagingFailure(
                team_id=team_id,
                kind=MessagingFailureKind.WORKFLOW_FAILING,
                resource_id=flow_id,
                resource_name=flow.name or "",
                signature=failure_signature(failing_steps.get((team_id, flow_id), {}), runs.failed),
                failed=runs.failed,
                total=runs.total,
                window_hours=int(WINDOW.total_seconds() // 3600),
                fix_url=absolute_uri(f"/project/{team_id}/workflows/{flow_id}/invocations"),
                creator_user_id=flow.created_by_id,
            )
        )

    # Episodes live on the project's main team, while a flow can run in a child environment.
    failing_flow_ids = {flow_id for _, flow_id in failing}
    open_episodes = MessagingNoticeEpisode.objects.unscoped().filter(
        kind=MessagingFailureKind.WORKFLOW_FAILING, closed_at__isnull=True
    )
    recovered = 0
    for team_id, resource_id in open_episodes.values_list("team_id", "resource_id"):
        if resource_id not in failing_flow_ids:
            report_recovered(team_id, MessagingFailureKind.WORKFLOW_FAILING, resource_id)
            recovered += 1
    return SweepResult(failing=len(failing), recovered=recovered)


def is_failing(runs: FlowRuns) -> bool:
    return runs.failed >= MIN_FAILED_RUNS and runs.failed >= MIN_FAILED_SHARE * runs.total


def failure_signature(failed_by_step: dict[str, int], failed_runs: int) -> str:
    return ",".join(sorted(step for step, failed in failed_by_step.items() if failed >= MIN_STEP_SHARE * failed_runs))


def _fetch_flows_over_failed_runs(since: datetime) -> list[FlowRuns]:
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
            GROUP BY team_id, app_source_id
            HAVING failed >= %(min_failed)s
            """,
            {
                "run_level": RUN_LEVEL_INSTANCE_ID,
                "since": since.strftime("%Y-%m-%dT%H:%M:%S"),
                "min_failed": MIN_FAILED_RUNS,
            },
            workload=Workload.OFFLINE,
        )
    return [FlowRuns(team_id=int(row[0]), flow_id=str(row[1]), failed=int(row[2]), total=int(row[3])) for row in rows]


def _fetch_failing_steps(
    since: datetime, flows: dict[tuple[int, str], FlowRuns]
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
            GROUP BY team_id, app_source_id, instance_id
            """,
            {
                "team_ids": sorted({team_id for team_id, _ in flows}),
                "flow_ids": sorted({flow_id for _, flow_id in flows}),
                "run_level": RUN_LEVEL_INSTANCE_ID,
                "since": since.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            workload=Workload.OFFLINE,
        )
    steps: dict[tuple[int, str], dict[str, int]] = {}
    for team_id, flow_id, step_id, failed in rows:
        key = (int(team_id), str(flow_id))
        if key in flows:
            steps.setdefault(key, {})[str(step_id)] = int(failed)
    return steps
