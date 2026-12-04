import logging
import dataclasses
from datetime import timedelta
from typing import Any

import dagster
from dagster import Backoff, Jitter, RetryPolicy
from pydantic import Field

from posthog.dags.common import JobOwners, run_in_processes

from products.web_analytics.backend.warming import demand_selection, volume_floor, warm_pass
from products.web_analytics.dags.web_preaggregated_utils import check_for_concurrent_runs

cache_warming_retry_policy = RetryPolicy(
    max_retries=3,
    delay=2,
    backoff=Backoff.EXPONENTIAL,
    jitter=Jitter.FULL,
)


@dagster.op
def publish_volume_floor_op(context: dagster.OpExecutionContext) -> bool:
    volume_floor.publish_volume_floor(context.log)
    return True


@dagster.op
def get_warmable_queries_op(context: dagster.OpExecutionContext, floor_published: bool = True) -> list[dict]:
    selection = demand_selection.select_warmable_queries(context.log)
    context.add_output_metadata(dataclasses.asdict(selection.summary))
    return selection.queries


class WarmQueriesConfig(dagster.Config):
    """Launchpad knobs for targeted warming runs. The hourly schedule sets only
    `release_window_seconds` and keeps the other defaults; a manual launch can
    scope a run.

    The concurrent-run guard makes launches of this job mutually exclusive with
    the hourly schedule, so bound a manual backfill with `limit` — an unbounded
    cold backfill can run for hours and starve the hourly refresh the whole time.
    """

    # full: warm everything selected (schedule default). refresh: only shapes
    # already warmed once (cache entry exists) — cheap freshness pass, no cold
    # builds. backfill: only never-warmed shapes (no cache entry) — coverage
    # expansion without re-touching the warm set.
    mode: str = "full"
    # Restrict to specific teams (empty = all selected teams).
    team_ids: list[int] = []
    # Process at most this many shapes, hottest first (0 = no limit).
    limit: int = 0
    # Spread the teams' start times over this many seconds (0 = start every team at once).
    # Capped at the hourly window because a window near the stall timeout can leave a
    # shard with only waiting workers, and the stall guard then kills a healthy pass.
    release_window_seconds: int = Field(default=0, ge=0, le=warm_pass.WARMING_RELEASE_WINDOW_SECONDS)


def split_warmable_queries(config: WarmQueriesConfig, queries: list[dict]) -> list[dict]:
    """Scope the selection and split it into team-disjoint shards.

    Each shard runs in its own process with its own GIL. HogQL compilation is
    CPU-bound Python, so threads inside one process serialize on the
    interpreter; real parallelism needs processes. Sharding by team keeps every
    potential duplicate cache key inside one shard (the dedupe set is keyed on
    (team_id, cache_key)), so no cross-process coordination is needed.
    """
    queries = warm_pass.scope_queries(queries, mode=config.mode, team_ids=config.team_ids, limit=config.limit)
    shards = warm_pass.warming_shard_count()
    buckets: dict[int, list[dict]] = {}
    for query_info in queries:
        buckets.setdefault(query_info["team_id"] % shards, []).append(query_info)
    return [
        {"mode": config.mode, "queries": buckets[shard_index], "release_window_seconds": config.release_window_seconds}
        for shard_index in sorted(buckets)
    ]


def _warm_shard(shard: dict) -> dict[str, Any]:
    return warm_pass.warm_queries(
        logging.getLogger(__name__),
        shard["mode"],
        shard["queries"],
        release_window=timedelta(seconds=shard["release_window_seconds"]),
    )


@dagster.op(retry_policy=cache_warming_retry_policy)
def warm_query_shards_op(context: dagster.OpExecutionContext, config: WarmQueriesConfig, queries: list[dict]) -> None:
    """Warm the selection with one process per team-disjoint shard, all inside this one op.

    Dagster+ bills each op execution, so the shards run as processes here rather than as one mapped op
    per shard. A failed shard fails the op only after every other shard finishes, and a retry warms the
    whole selection again, where shapes already warm come back as skipped.
    """
    shards = split_warmable_queries(config, queries)
    shape_count = sum(len(shard["queries"]) for shard in shards)
    context.log.info(f"Split {shape_count} shapes into {len(shards)} shards (mode={config.mode})")
    try:
        results = run_in_processes(_warm_shard, shards)
    except warm_pass.WarmingPassDeadlineExceeded as error:
        # Non-retryable: the op's retry policy would reset the clock and
        # hold the schedule slot for another full deadline per attempt;
        # the next scheduled run resumes incrementally instead.
        raise dagster.Failure(str(error), allow_retries=False) from error
    context.add_output_metadata(warm_pass.merge_shard_metadata(results))


@dagster.op
def report_warming_plan_op(context: dagster.OpExecutionContext, queries: list[dict]) -> None:
    plan = demand_selection.plan_warming(context.log, queries)
    context.add_output_metadata(
        {
            "dry_run": True,
            **dataclasses.asdict(plan),
            "top_10_teams_by_shape_count": str(plan.top_10_teams_by_shape_count),
        }
    )


@dagster.job(
    description="Warms web analytics query cache and precompute buckets for frequently-run queries fleet-wide",
    tags={
        "owner": JobOwners.TEAM_ANALYTICS.value,
        "dagster/web_analytics_cache_warming": "web_analytics_cache_warming",
        # Run-level backstop, enforced by Dagster run monitoring. The in-op
        # guards (stall windows, pass deadline) only bound executing shard
        # code; a run can also zombie at the orchestration layer — steps dying
        # to infra and idling between retries — while mutual exclusion skips
        # every scheduled tick. Sized above the worst legitimate case (3h shard
        # deadline + retry + step scheduling), far below the days a zombie
        # otherwise holds the slot.
        "dagster/max_runtime": 6 * 3600,
        # The agent default is 2 CPUs / 8Gi (charts: argocd/dagster/values). The
        # sharded pass runs one subprocess per shard, each compiling HogQL on its
        # own core, so the run pod needs CPU for the shards and memory for that
        # many Django interpreters. Capped at 6 CPUs: the dagster nodepool runs
        # 8-core nodes with ~7.9 allocatable, so an 8-CPU request never schedules.
        # Memory is temporarily 16Gi (was 12Gi) because runs were still OOM-killed
        # at 12Gi; lower it again once peak run memory is back under 12Gi.
        "dagster-k8s/config": {
            "container_config": {
                "resources": {
                    "requests": {"cpu": "6000m", "memory": "16Gi"},
                    "limits": {"memory": "16Gi"},
                }
            }
        },
    },
)
def web_analytics_cache_warming_job():
    floor_published = publish_volume_floor_op()
    queries = get_warmable_queries_op(floor_published)
    # Aliased so the config path stays ops.warm_queries_op.config — the shard op
    # takes the same WarmQueriesConfig, so saved Launchpad configs written for
    # the pre-sharding single op keep binding unchanged.
    warm_query_shards_op.alias("warm_queries_op")(queries)


@dagster.job(
    description="Dry run: report how many web analytics query shapes cache warming would warm, without warming",
    tags={
        "owner": JobOwners.TEAM_ANALYTICS.value,
        "dagster/web_analytics_cache_warming": "web_analytics_cache_warming_dry_run",
    },
)
def web_analytics_cache_warming_dry_run_job():
    queries = get_warmable_queries_op()
    report_warming_plan_op(queries)


@dagster.schedule(
    cron_schedule="3 * * * *",
    job=web_analytics_cache_warming_job,
    execution_timezone="UTC",
    tags={"owner": JobOwners.TEAM_ANALYTICS.value},
)
def web_analytics_cache_warming_schedule(context: dagster.ScheduleEvaluationContext):
    skip_reason = check_for_concurrent_runs(context)
    if skip_reason:
        return skip_reason

    return dagster.RunRequest(
        run_config={
            "ops": {"warm_queries_op": {"config": {"release_window_seconds": warm_pass.WARMING_RELEASE_WINDOW_SECONDS}}}
        }
    )
