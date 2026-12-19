"""Constants that code outside `temporal/` reads, kept here so importing them does not load temporalio or the worker graph."""

import datetime as dt
from uuid import UUID

APPLY_SCANNER_WORKFLOW_NAME = "replay-vision-apply-scanner"
BUILD_BENCHMARK_WORKFLOW_NAME = "replay-vision-build-benchmark"

# Shared by the sweep's children and the on-demand /observe/ trigger; the orphan cutoff in `temporal/constants.py` leans on it.
# Must exceed the worst-case failure chain in `temporal/workflow.py`, where every phase spends its full schedule_to_close
# budget before the terminal mark runs: create 3m + prepare 5m + rasterize 40m + upload 20m + provider 25m +
# finalize 8m + terminal mark 3m + cleanup 1m = 105m. The headroom covers task-queue
# scheduling latency between phases. If this timeout wins instead of an activity, the workflow's except block never runs and the
# row is stranded in `running` until the reaper's orphan cutoff.
APPLY_SCANNER_EXECUTION_TIMEOUT = dt.timedelta(minutes=110)

# Signals source identity, which must match the registered (SourceProduct, SourceType) pair and schema variant.
# Prefixed so it stays unambiguous when imported alongside other products' signal-source constants.
VISION_SIGNALS_SOURCE_PRODUCT = "replay_vision"
VISION_SIGNALS_SOURCE_TYPE = "scanner_finding"

# Hard ceiling on a single scanner's concurrently-running apply-scanner workflows. Bounds one bad config
# (broad filter on a high-volume team) from monopolising the shared rasterizer queue + provider concurrency.
MAX_IN_FLIGHT_APPLIES_PER_SCANNER = 150
# Team-wide ceiling across all of a team's scanners and on-demand triggers, so N scanners can't hold
# N x 150 rasterizer slots. Fairness only; the rasterizer scales horizontally for total throughput.
MAX_IN_FLIGHT_APPLIES_PER_TEAM = 300

# Slots at each cap that scheduled dispatch (sweep, backfill) must leave free, so a user-initiated
# observe still admits when scheduled work is saturated; on-demand admission checks the full caps.
ON_DEMAND_RESERVED_SCANNER_SLOTS = 25
ON_DEMAND_RESERVED_TEAM_SLOTS = 50

# A backfill's dispatches count toward the shared per-scanner/per-team caps but never fill more than
# this many slots, so live sweeps always retain rasterizer + provider capacity.
MAX_IN_FLIGHT_APPLIES_PER_BACKFILL = 50


def team_in_flight_cap(*, scheduled: bool) -> int:
    """The team's in-flight cap; scheduled dispatch stops short of it by the on-demand reserve."""
    return MAX_IN_FLIGHT_APPLIES_PER_TEAM - (ON_DEMAND_RESERVED_TEAM_SLOTS if scheduled else 0)


def scanner_in_flight_cap(*, scheduled: bool) -> int:
    """One scanner's in-flight cap; scheduled dispatch stops short of it by the on-demand reserve."""
    return MAX_IN_FLIGHT_APPLIES_PER_SCANNER - (ON_DEMAND_RESERVED_SCANNER_SLOTS if scheduled else 0)


def build_apply_scanner_workflow_id(scanner_id: UUID, session_id: str) -> str:
    """Deterministic Temporal workflow id for one (scanner, session) application."""
    return f"{APPLY_SCANNER_WORKFLOW_NAME}-{scanner_id}-{session_id}"
