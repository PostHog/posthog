"""
Coordinator workflow for daily trace clustering.

This workflow discovers teams dynamically via the team discovery activity
and spawns child workflows to cluster traces for each team.

Uses continue_as_new after each batch to keep the workflow history bounded
(Temporal has a 50K event limit per execution).

Per-team child workflows handle the case where a team has no traces
gracefully (returning empty results).
"""

import dataclasses
from datetime import timedelta
from typing import Any

import structlog
import temporalio
from temporalio.workflow import ChildWorkflowHandle

from posthog.temporal.ai_observability.trace_clustering import constants
from posthog.temporal.ai_observability.trace_clustering.constants import (
    CHILD_WORKFLOW_ID_PREFIX,
    COORDINATOR_WORKFLOW_NAME,
    GENERATION_CHILD_WORKFLOW_ID_PREFIX,
)
from posthog.temporal.ai_observability.trace_clustering.models import (
    AnalysisLevel,
    ClusteringResult,
    ClusteringWorkflowInputs,
)
from posthog.temporal.ai_observability.trace_clustering.workflow import DailyTraceClusteringWorkflow
from posthog.temporal.common.base import PostHogWorkflow

with temporalio.workflow.unsafe.imports_passed_through():
    from posthog.temporal.ai_observability.coordinator_metrics import (
        increment_team_failed,
        increment_team_succeeded,
        record_jobs_dispatched,
        record_teams_discovered,
    )
    from posthog.temporal.ai_observability.shared_activities import (
        CLUSTERING_OPT_IN_PATCH_ID,
        FetchAllClusteringFiltersInput,
        FetchAllClusteringJobsInput,
        JobConfig,
        fetch_all_clustering_filters_activity,
        fetch_all_clustering_jobs_activity,
        resolve_level_jobs_for_team,
    )
    from posthog.temporal.ai_observability.team_discovery import (
        DISCOVERY_ACTIVITY_RETRY_POLICY,
        DISCOVERY_ACTIVITY_TIMEOUT,
        DISCOVERY_FAIL_CLOSED_PATCH_ID,
        GUARANTEED_TEAM_IDS,
        TeamDiscoveryInput,
        get_team_ids_for_ai_observability,
    )

    from products.ai_observability.backend.facade.clustering_runtime import (
        PLAN_CLUSTER_TRENDS,
        RUN_CLUSTER_TREND_DAY,
        TrendTarget,
    )

logger = structlog.get_logger(__name__)


def _empty_clustering_results() -> dict[str, Any]:
    return {
        "teams_succeeded": 0,
        "teams_failed": 0,
        "failed_team_ids": [],
        "total_items": 0,
        "total_clusters": 0,
    }


@dataclasses.dataclass
class TraceClusteringCoordinatorInputs:
    """Inputs for the coordinator workflow."""

    analysis_level: AnalysisLevel = "trace"  # "trace" or "generation"
    lookback_days: int = constants.DEFAULT_LOOKBACK_DAYS
    max_samples: int = constants.DEFAULT_MAX_SAMPLES
    min_k: int = constants.DEFAULT_MIN_K
    max_k: int = constants.DEFAULT_MAX_K
    max_concurrent_teams: int = constants.DEFAULT_MAX_CONCURRENT_TEAMS
    # Fields used by continue_as_new to carry state across continuations.
    # When remaining_team_ids is set, team discovery is skipped.
    remaining_team_ids: list[int] | None = None
    per_team_filters: dict[str, list[dict[str, Any]]] | None = None
    per_team_jobs: dict[str, list[dict[str, Any]]] | None = None
    results_so_far: dict[str, Any] | None = None


@temporalio.workflow.defn(name=COORDINATOR_WORKFLOW_NAME)
class TraceClusteringCoordinatorWorkflow(PostHogWorkflow):
    """
    Coordinator workflow that discovers teams dynamically and spawns child
    workflows for each team. Teams with no traces will complete quickly
    with empty results.

    Uses continue_as_new to keep history bounded when processing many teams.
    """

    @staticmethod
    def parse_inputs(inputs: list[str]) -> TraceClusteringCoordinatorInputs:
        """Parse workflow inputs from string list."""
        return TraceClusteringCoordinatorInputs(
            analysis_level="generation" if len(inputs) > 0 and inputs[0] == "generation" else "trace",
            lookback_days=int(inputs[1]) if len(inputs) > 1 else constants.DEFAULT_LOOKBACK_DAYS,
            max_samples=int(inputs[2]) if len(inputs) > 2 else constants.DEFAULT_MAX_SAMPLES,
            min_k=int(inputs[3]) if len(inputs) > 3 else constants.DEFAULT_MIN_K,
            max_k=int(inputs[4]) if len(inputs) > 4 else constants.DEFAULT_MAX_K,
            max_concurrent_teams=int(inputs[5]) if len(inputs) > 5 else constants.DEFAULT_MAX_CONCURRENT_TEAMS,
        )

    @temporalio.workflow.run
    async def run(self, inputs: TraceClusteringCoordinatorInputs) -> dict[str, Any]:
        """Execute coordinator workflow."""
        # Phase A: resolve teams and filters.
        # On continuation legs, these are passed in directly to avoid
        # re-running expensive ClickHouse queries.
        if inputs.remaining_team_ids is not None:
            team_ids = inputs.remaining_team_ids
            # Temporal JSON serialization converts int dict keys to strings
            per_team_filters: dict[int, list[dict[str, Any]]] = (
                {int(k): v for k, v in inputs.per_team_filters.items()} if inputs.per_team_filters else {}
            )
            per_team_jobs: dict[int, list[JobConfig]] = {}
            if inputs.per_team_jobs:
                for k, job_dicts in inputs.per_team_jobs.items():
                    per_team_jobs[int(k)] = [JobConfig(**jd) for jd in job_dicts]
            results_so_far = inputs.results_so_far or _empty_clustering_results()
            logger.info(
                "Resuming clustering coordinator after continue_as_new",
                remaining_teams=len(team_ids),
                teams_succeeded_so_far=results_so_far["teams_succeeded"],
            )
        else:
            logger.info(
                "Starting trace clustering coordinator",
                analysis_level=inputs.analysis_level,
                lookback_days=inputs.lookback_days,
                max_samples=inputs.max_samples,
            )

            try:
                team_ids = await temporalio.workflow.execute_activity(
                    get_team_ids_for_ai_observability,
                    TeamDiscoveryInput(),
                    start_to_close_timeout=DISCOVERY_ACTIVITY_TIMEOUT,
                    retry_policy=DISCOVERY_ACTIVITY_RETRY_POLICY,
                )
            except Exception:
                if temporalio.workflow.patched(DISCOVERY_FAIL_CLOSED_PATCH_ID):
                    raise
                logger.warning("Team discovery activity failed, falling back to guaranteed teams", exc_info=True)
                team_ids = sorted(GUARANTEED_TEAM_IDS)

            logger.info("Processing discovered teams", team_count=len(team_ids), team_ids=team_ids)
            record_teams_discovered(len(team_ids), "clustering", inputs.analysis_level)

            # Fetch clustering jobs for all teams
            per_team_jobs = {}
            try:
                per_team_jobs = await temporalio.workflow.execute_activity(
                    fetch_all_clustering_jobs_activity,
                    FetchAllClusteringJobsInput(team_ids=team_ids),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=temporalio.common.RetryPolicy(maximum_attempts=2),
                )
            except Exception:
                logger.warning("Failed to fetch clustering jobs, falling back to filters", exc_info=True)

            # Always fetch legacy filters — used for teams without jobs
            per_team_filters = {}
            try:
                per_team_filters = await temporalio.workflow.execute_activity(
                    fetch_all_clustering_filters_activity,
                    FetchAllClusteringFiltersInput(team_ids=team_ids),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=temporalio.common.RetryPolicy(maximum_attempts=2),
                )
            except Exception:
                logger.warning("Failed to fetch clustering filters, proceeding without filters", exc_info=True)

            results_so_far = _empty_clustering_results()

        # Phase B: process teams in batches, using continue_as_new to keep
        # the workflow history bounded.
        max_concurrent = inputs.max_concurrent_teams
        child_id_prefix = (
            GENERATION_CHILD_WORKFLOW_ID_PREFIX if inputs.analysis_level == "generation" else CHILD_WORKFLOW_ID_PREFIX
        )

        for batch_start in range(0, len(team_ids), max_concurrent):
            batch = team_ids[batch_start : batch_start + max_concurrent]

            # Start all workflows in batch concurrently
            workflow_handles: list[tuple[int, ChildWorkflowHandle[DailyTraceClusteringWorkflow, ClusteringResult]]] = []
            for team_id in batch:
                team_jobs = per_team_jobs.get(team_id, [])
                level_jobs = resolve_level_jobs_for_team(
                    team_jobs=team_jobs,
                    analysis_level=inputs.analysis_level,
                    legacy_event_filters=per_team_filters.get(team_id, []),
                    allow_legacy_fallback=not temporalio.workflow.patched(CLUSTERING_OPT_IN_PATCH_ID),
                )
                if not level_jobs:
                    logger.info(
                        "Skipping team for analysis level with no matching clustering jobs",
                        team_id=team_id,
                        analysis_level=inputs.analysis_level,
                    )
                    continue

                for job in level_jobs:
                    child_suffix = f"-{team_id}-{job.job_id}" if job.job_id else f"-{team_id}"
                    handle = await temporalio.workflow.start_child_workflow(
                        DailyTraceClusteringWorkflow.run,
                        ClusteringWorkflowInputs(
                            team_id=team_id,
                            analysis_level=inputs.analysis_level,
                            lookback_days=inputs.lookback_days,
                            max_samples=inputs.max_samples,
                            min_k=inputs.min_k,
                            max_k=inputs.max_k,
                            event_filters=job.event_filters,
                            job_id=job.job_id,
                            job_name=job.name,
                        ),
                        id=f"{child_id_prefix}{child_suffix}-{temporalio.workflow.now().isoformat()}",
                        execution_timeout=constants.WORKFLOW_EXECUTION_TIMEOUT,
                        retry_policy=constants.COORDINATOR_CHILD_WORKFLOW_RETRY_POLICY,
                        parent_close_policy=temporalio.workflow.ParentClosePolicy.TERMINATE,
                    )
                    workflow_handles.append((team_id, handle))

            if workflow_handles:
                record_jobs_dispatched(len(workflow_handles), "clustering", inputs.analysis_level)

            # Wait for all workflows in batch to complete
            for team_id, handle in workflow_handles:
                try:
                    workflow_result: ClusteringResult = await handle
                    results_so_far["total_clusters"] += workflow_result.metrics.num_clusters
                    results_so_far["total_items"] += workflow_result.metrics.total_items_analyzed
                    results_so_far["teams_succeeded"] += 1
                    increment_team_succeeded("clustering", inputs.analysis_level)

                    logger.info(
                        "Completed clustering for team",
                        team_id=team_id,
                        items=workflow_result.metrics.total_items_analyzed,
                        clusters=workflow_result.metrics.num_clusters,
                    )

                except Exception:
                    logger.exception("Failed to cluster team", team_id=team_id)
                    results_so_far["failed_team_ids"].append(team_id)
                    results_so_far["teams_failed"] += 1
                    increment_team_failed("clustering", inputs.analysis_level)

            # After each batch, check if Temporal suggests continuing as new
            # to keep the history size bounded.
            remaining = team_ids[batch_start + max_concurrent :]
            if remaining and temporalio.workflow.info().is_continue_as_new_suggested():
                logger.info(
                    "Continuing as new to keep history bounded",
                    teams_remaining=len(remaining),
                    teams_processed_this_leg=batch_start + len(batch),
                )
                # Serialize for Temporal JSON (string keys)
                serializable_filters = {str(k): v for k, v in per_team_filters.items()}
                serializable_jobs = {str(k): [dataclasses.asdict(j) for j in v] for k, v in per_team_jobs.items()}
                temporalio.workflow.continue_as_new(
                    TraceClusteringCoordinatorInputs(
                        analysis_level=inputs.analysis_level,
                        lookback_days=inputs.lookback_days,
                        max_samples=inputs.max_samples,
                        min_k=inputs.min_k,
                        max_k=inputs.max_k,
                        max_concurrent_teams=inputs.max_concurrent_teams,
                        remaining_team_ids=remaining,
                        per_team_filters=serializable_filters,
                        per_team_jobs=serializable_jobs,
                        results_so_far=results_so_far,
                    )
                )

        # Final leg: return accumulated results
        total_teams = results_so_far["teams_succeeded"] + results_so_far["teams_failed"]
        logger.info(
            "Trace clustering coordinator completed",
            teams_processed=total_teams,
            teams_succeeded=results_so_far["teams_succeeded"],
            teams_failed=results_so_far["teams_failed"],
            total_items=results_so_far["total_items"],
            total_clusters=results_so_far["total_clusters"],
        )

        return {
            "teams_processed": total_teams,
            "teams_succeeded": results_so_far["teams_succeeded"],
            "teams_failed": results_so_far["teams_failed"],
            "failed_team_ids": results_so_far["failed_team_ids"],
            "total_items": results_so_far["total_items"],
            "total_clusters": results_so_far["total_clusters"],
        }


@temporalio.workflow.defn(name=constants.CLUSTER_TREND_WORKFLOW_NAME)
class ClusterTrendWorkflow(PostHogWorkflow):
    @temporalio.workflow.run
    async def run(self) -> dict[str, int]:
        plan = await temporalio.workflow.execute_activity(
            PLAN_CLUSTER_TRENDS,
            temporalio.workflow.now().isoformat(),
            result_type=list[TrendTarget],
            start_to_close_timeout=DISCOVERY_ACTIVITY_TIMEOUT,
            retry_policy=DISCOVERY_ACTIVITY_RETRY_POLICY,
        )
        failed_jobs: set[tuple[int, str]] = set()
        first_failure = None
        for target in plan:
            job = (target.team_id, target.job_id)
            if job in failed_jobs:
                continue
            try:
                await temporalio.workflow.execute_activity(
                    RUN_CLUSTER_TREND_DAY,
                    target,
                    start_to_close_timeout=constants.COMPUTE_ACTIVITY_TIMEOUT + constants.LLM_ACTIVITY_TIMEOUT,
                    schedule_to_close_timeout=constants.COMPUTE_SCHEDULE_TO_CLOSE_TIMEOUT
                    + constants.LLM_SCHEDULE_TO_CLOSE_TIMEOUT,
                    heartbeat_timeout=constants.LLM_HEARTBEAT_TIMEOUT,
                    retry_policy=constants.COMPUTE_ACTIVITY_RETRY_POLICY,
                )
            except temporalio.exceptions.ActivityError as error:
                failed_jobs.add(job)
                first_failure = first_failure or error
        if first_failure is not None:
            raise first_failure
        return {"trend_days": len(plan)}
