"""Which sources evaluate for real, and how the dispatcher starts each one.

A source's evaluation lives in that source's product, so the dispatcher starts it by name
rather than by class. The alerts product imports nothing from a source.

A source absent from this map keeps the noop evaluation path.
"""

import zlib
import datetime as dt
from typing import Final

from django.conf import settings

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.contracts import SourceKind
from products.alerts_platform.backend.logic.demand import DISCOVERY_LIMIT_PER_SOURCE


@frozen
class SourceBinding:
    workflow: str
    # The evaluation workflow runs here, and so does every activity it starts without naming a
    # queue. Sources share the evaluation queue while their checks finish in seconds. A source
    # whose checks hold a worker slot for minutes, such as one that calls a model per check,
    # needs a queue of its own so that it cannot take the slots another source needs. That queue
    # must also register the record-outcomes activity.
    task_queue: str
    # What an evaluation gets end to end: its reads, its write, and the delivery children it
    # starts. It has to hold every attempt a source's activities allow, because an attempt cut
    # off here is a batch that decided something and recorded nothing. Evaluations are abandoned
    # rather than awaited, so this does not have to fit inside the tick. It does hold the key for
    # its duration, which is what blocks a slow evaluation's own re-dispatch.
    evaluation_timeout: dt.timedelta
    # Batch keys one tick hands this source. Each key starts a workflow, so a source that admits
    # fewer checks than discovery finds would otherwise start workflows that return having done
    # nothing.
    discovery_limit: int
    # The wait before an evaluation counts towards completion lag, so the spread plus a typical
    # batch has to stay inside the source's completion-lag SLO.
    start_spread: dt.timedelta = dt.timedelta(0)

    def __post_init__(self) -> None:
        if self.discovery_limit < 1:
            raise ValueError("A source's discovery limit must be at least 1")
        if not dt.timedelta(0) <= self.start_spread < dt.timedelta(minutes=1):
            raise ValueError("A source's start spread must be at least 0 and under one minute")

    def start_offset_seconds(self, source: SourceKind, team_id: int, chunk: int = 0) -> float:
        """How long after dispatch a key's evaluation starts, at least 0 and under `start_spread`.

        Fixed per team and chunk, so a team's batches stay one minute apart and never overlap more
        than they would without a spread, while one team's chunks spread across the window. A CRC
        rather than `hash()`, because `hash()` of a string is salted per process and the
        dispatcher's replays have to agree on the value.
        """
        window_ms = int(self.start_spread.total_seconds() * 1000)
        if window_ms == 0:
            return 0.0
        # Chunk 0 hashes what an unchunked key always hashed, so its offset does not move.
        name = f"{source.value}:{team_id}" if chunk == 0 else f"{source.value}:{team_id}:{chunk}"
        return zlib.crc32(name.encode()) % window_ms / 1000


APPEARANCE_WORKFLOW_NAME = "alerts-platform-appearance-evaluate"
# Every source's appearance alerts run here, whatever binding the source has for its threshold alerts.
# Their checks read Postgres, plus at most one feed read per project.
APPEARANCE_BINDING: Final = SourceBinding(
    workflow=APPEARANCE_WORKFLOW_NAME,
    task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
    evaluation_timeout=dt.timedelta(seconds=120),
    discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
)

SOURCE_BINDINGS: dict[SourceKind, SourceBinding] = {
    SourceKind.LOGS: SourceBinding(
        workflow="logs-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=120),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
        start_spread=dt.timedelta(seconds=20),
    ),
    SourceKind.INSIGHT: SourceBinding(
        workflow="insight-alert-platform-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(minutes=22),
        # Not the pool size. A check frees its slot in seconds, so the pool turns over many times a
        # tick, and a limit equal to its size caps checks per minute far below what it can run.
        discovery_limit=settings.ALERTS_PLATFORM_INSIGHT_KEYS_PER_TICK,
        start_spread=dt.timedelta(seconds=45),
    ),
    SourceKind.BILLING: SourceBinding(
        workflow="billing-alert-platform-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(minutes=2),
        discovery_limit=settings.ALERTS_PLATFORM_BILLING_KEYS_PER_TICK,
    ),
    # One workflow serves both warehouse kinds. Its checks read Postgres rows, so they finish in seconds.
    SourceKind.WAREHOUSE_SOURCE: SourceBinding(
        workflow="warehouse-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=60),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
    ),
    SourceKind.WAREHOUSE_DESTINATION: SourceBinding(
        workflow="warehouse-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=60),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
    ),
    # One PromQL instant query per check through Snuffle. A batch stops starting queries at its budget.
    SourceKind.METRICS: SourceBinding(
        workflow="metrics-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=120),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
        start_spread=dt.timedelta(seconds=20),
    ),
    # One `trace_spans` query per check on the logs cluster. A batch stops starting queries at its budget.
    SourceKind.TRACES: SourceBinding(
        workflow="traces-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=120),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
    ),
    # Postgres reads of the issue change log, plus an exception property fetch per filtered change.
    SourceKind.ERROR_TRACKING: SourceBinding(
        workflow="error-tracking-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=120),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
    ),
    SourceKind.DATA_MODELING: SourceBinding(
        workflow="data-modeling-alert-evaluate",
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        evaluation_timeout=dt.timedelta(seconds=60),
        discovery_limit=DISCOVERY_LIMIT_PER_SOURCE,
    ),
}


def source_evaluation_timeout(source: SourceKind) -> dt.timedelta:
    return SOURCE_BINDINGS[source].evaluation_timeout


def discovery_limits() -> dict[SourceKind, int]:
    return {source: binding.discovery_limit for source, binding in SOURCE_BINDINGS.items()}
