import gzip
import json
import asyncio
import logging
import dataclasses
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import get_args

import django

import structlog
from prometheus_client import Counter
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.storage import object_storage
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.heartbeat_sync import HeartbeaterSync
from posthog.temporal.common.utils import asyncify

from products.web_analytics.backend.temporal.cache_warming.types import (
    EXECUTION_TIMEOUT,
    CacheWarmingInputs,
    SelectionInputs,
    SelectionResult,
    ShardInputs,
    ShardResult,
    WarmingMode,
)
from products.web_analytics.backend.warming import demand_selection, volume_floor, warm_pass

LOGGER = structlog.get_logger(__name__)
PASS_LOG = logging.getLogger(warm_pass.__name__)

INVALID_INPUTS_ERROR = "InvalidWarmingInputs"
PASS_DEADLINE_ERROR = "WarmingPassDeadlineExceeded"

RUN_QUERIES_PREFIX = "web_analytics/warming_runs"
RUN_HOUR_FORMAT = "%Y%m%d%H"


def run_key_for(started_at: datetime, run_id: str) -> str:
    return f"{started_at.astimezone(UTC):{RUN_HOUR_FORMAT}}/{run_id}"


def run_queries_key(run_key: str, shard_index: int) -> str:
    return f"{RUN_QUERIES_PREFIX}/{run_key}/{shard_index}.json.gz"


def invalid_inputs_reason(inputs: CacheWarmingInputs) -> str | None:
    if inputs.mode not in get_args(WarmingMode):
        return f"mode must be one of {', '.join(get_args(WarmingMode))}"
    if inputs.limit < 0:
        return "limit must be 0 (no limit) or positive"
    if not 0 <= inputs.release_window_seconds <= warm_pass.WARMING_RELEASE_WINDOW_SECONDS:
        return f"release_window_seconds must be between 0 and {warm_pass.WARMING_RELEASE_WINDOW_SECONDS}"
    return None


def write_run_queries(run_key: str, queries: list[dict], shard_count: int) -> None:
    shards: list[list[dict]] = [[] for _ in range(shard_count)]
    for query in queries:
        shards[query["team_id"] % shard_count].append(query)
    for shard_index, shard in enumerate(shards):
        object_storage.write(run_queries_key(run_key, shard_index), gzip.compress(json.dumps(shard).encode()))


def read_run_queries(run_key: str, shard_index: int) -> list[dict]:
    raw = object_storage.read_bytes(run_queries_key(run_key, shard_index), missing_ok=True)
    if raw is None:
        raise ApplicationError(f"Warming run {run_key} has no stored shard {shard_index}", non_retryable=True)
    return json.loads(gzip.decompress(raw))


def counter_values(counter: Counter) -> dict[str, float]:
    return {
        json.dumps(sample.labels, sort_keys=True): sample.value
        for metric in counter.collect()
        for sample in metric.samples
        if sample.name.endswith("_total")
    }


def counter_increase(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    increase = {labels: value - before.get(labels, 0.0) for labels, value in after.items()}
    return {labels: value for labels, value in increase.items() if value > 0}


def record_counter_increase(counter: Counter, increase: dict[str, float]) -> None:
    for labels, value in increase.items():
        counter.labels(**json.loads(labels)).inc(value)


@activity.defn(name="web-analytics-cache-warming-volume-floor")
@asyncify
def publish_volume_floor_activity() -> None:
    with HeartbeaterSync(logger=LOGGER):
        volume_floor.publish_volume_floor(PASS_LOG)


@activity.defn(name="web-analytics-cache-warming-select")
@asyncify
def select_warmable_queries_activity(inputs: SelectionInputs) -> SelectionResult:
    request = inputs.request
    with HeartbeaterSync(logger=LOGGER):
        selection = demand_selection.select_warmable_queries(PASS_LOG)
        queries = warm_pass.scope_queries(
            selection.queries, mode=request.mode, team_ids=request.team_ids, limit=request.limit
        )
        LOGGER.info("web_analytics_warming_selection", **dataclasses.asdict(selection.summary))
        if request.dry_run:
            shard_count = 0
            demand_selection.plan_warming(PASS_LOG, queries)
        else:
            shard_count = warm_pass.warming_shard_count()
            write_run_queries(inputs.run_key, queries, shard_count)
    return SelectionResult(
        run_key=inputs.run_key,
        shard_count=shard_count,
        shape_count=len(queries),
        team_count=len({query["team_id"] for query in queries}),
    )


def warm_shard(inputs: ShardInputs) -> ShardResult:
    queries = read_run_queries(inputs.run_key, inputs.shard_index)
    queries_before = counter_values(warm_pass.WARMING_QUERIES_COUNTER)
    decisions_before = counter_values(warm_pass.WARMING_MODEL_DECISIONS_COUNTER)
    metadata = warm_pass.warm_queries(
        PASS_LOG, inputs.mode, queries, release_window=timedelta(seconds=inputs.release_window_seconds)
    )
    return ShardResult(
        shape_count=len(queries),
        outcomes={key: value for key, value in metadata.items() if isinstance(value, int) and key != "concurrency"},
        query_outcomes=counter_increase(queries_before, counter_values(warm_pass.WARMING_QUERIES_COUNTER)),
        model_decisions=counter_increase(decisions_before, counter_values(warm_pass.WARMING_MODEL_DECISIONS_COUNTER)),
    )


async def run_shard_in_child_process(inputs: ShardInputs) -> ShardResult:
    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"), initializer=django.setup)
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, warm_shard, inputs)
    except BaseException:
        pool.terminate_workers()
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


@activity.defn(name="web-analytics-cache-warming-shard")
async def warm_shard_activity(inputs: ShardInputs) -> ShardResult:
    async with Heartbeater(details=(inputs.shard_index,), factor=4):
        try:
            result = await run_shard_in_child_process(inputs)
        except warm_pass.WarmingPassDeadlineExceeded as error:
            raise ApplicationError(str(error), type=PASS_DEADLINE_ERROR, non_retryable=True) from error
    record_counter_increase(warm_pass.WARMING_QUERIES_COUNTER, result.query_outcomes)
    record_counter_increase(warm_pass.WARMING_MODEL_DECISIONS_COUNTER, result.model_decisions)
    LOGGER.info(
        "web_analytics_warming_shard_finished",
        shard_index=inputs.shard_index,
        shape_count=result.shape_count,
        **result.outcomes,
    )
    return result


def _is_expired_run_key(key: str, cutoff: datetime) -> bool:
    hour = key.removeprefix(f"{RUN_QUERIES_PREFIX}/").split("/", 1)[0]
    try:
        return datetime.strptime(hour, RUN_HOUR_FORMAT).replace(tzinfo=UTC) < cutoff
    except ValueError:
        return True


def delete_run_queries(run_key: str, now: datetime) -> None:
    own_prefix = f"{RUN_QUERIES_PREFIX}/{run_key}/"
    cutoff = now - EXECUTION_TIMEOUT - timedelta(hours=2)
    keys = [
        key
        for key in object_storage.iter_keys(f"{RUN_QUERIES_PREFIX}/")
        if key.startswith(own_prefix) or _is_expired_run_key(key, cutoff)
    ]
    if not keys:
        return
    failed = object_storage.delete_objects(keys)
    if failed:
        raise RuntimeError(f"Object storage kept {len(failed)} of {len(keys)} warming run files")


@activity.defn(name="web-analytics-cache-warming-cleanup")
@asyncify
def delete_run_queries_activity(run_key: str) -> None:
    delete_run_queries(run_key, datetime.now(UTC))
