from dataclasses import field
from datetime import timedelta
from typing import Literal

from posthog.dataclasses import frozen

WORKFLOW_NAME = "web-analytics-cache-warming"
SCHEDULE_ID = "web-analytics-cache-warming-schedule"
SCHEDULE_INTERVAL = timedelta(hours=1)
SCHEDULE_OFFSET = timedelta(minutes=3)
EXECUTION_TIMEOUT = timedelta(hours=6)

WarmingMode = Literal["full", "refresh", "backfill"]


@frozen
class CacheWarmingInputs:
    mode: WarmingMode = "full"
    team_ids: list[int] = field(default_factory=list)
    limit: int = 0
    release_window_seconds: int = 0
    dry_run: bool = False


@frozen
class SelectionInputs:
    run_key: str
    request: CacheWarmingInputs


@frozen
class SelectionResult:
    run_key: str
    shard_count: int
    shape_count: int
    team_count: int


@frozen
class ShardInputs:
    run_key: str
    shard_index: int
    mode: WarmingMode
    release_window_seconds: int


@frozen
class ShardResult:
    shape_count: int
    outcomes: dict[str, int]
    query_outcomes: dict[str, float]
    model_decisions: dict[str, float]


@frozen
class CacheWarmingResult:
    shape_count: int
    team_count: int
    outcomes: dict[str, int]
