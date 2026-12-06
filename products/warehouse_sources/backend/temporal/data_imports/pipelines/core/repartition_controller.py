"""Detection + gating for the automated in-place repartition controller.

Measures per-partition size after a sync (cheap — read from the Delta log) and, when a table's
largest partition outgrows the memory-safe budget, records a `repartition_pending` target on the
schema. The next run's pre-extraction activity performs the rewrite (see `repartition.py` and
`workflow_activities/repartition_table.py`). Everything is observable via PostHog events.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

import deltalake as deltalake
import structlog
import posthoganalytics
from dateutil import parser
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.utils import get_machine_id

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema, PartitionPolicy
from products.warehouse_sources.backend.models.oom_event import ExternalDataSchemaOOMEvent
from products.warehouse_sources.backend.models.repartition_history import (
    ExternalDataSchemaRepartition,
    PartitionScheme,
    RepartitionStatus,
    RepartitionTransition,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    is_transient_maintenance_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition import (
    COARSEN_MIN_REDUCTION_FACTOR,
    measure_partition_bytes,
    select_coarsen_target,
    select_repartition_target,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    DELTA_COARSEN_DECLINE_TOTAL,
    DELTA_REPARTITION_SKIP_TOTAL,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_schema_flag_enabled

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

LOGGER = structlog.get_logger(__name__)

# Gates pausing a schema's imports while a multi-budget rewrite converges. Off by default:
# repartitioning a table costs us worker time, pausing its imports costs the customer freshness, so
# the second is not a decision the first should make.
WAREHOUSE_REPARTITION_HOLD_FLAG = "data-warehouse-repartition-hold"

# Lets the automatic coarsening path size keyed md5 tables by merge parallelism. Release it to one
# table with a `schema_id` condition before rolling out wider.
WAREHOUSE_MERGE_AUTO_COARSEN_FLAG = "data-warehouse-merge-auto-coarsen"

# Lets a team choose a partitioning policy per table. Off means every table runs the auto tuning,
# whatever its stored policy, so turning the flag off is always safe.
WAREHOUSE_PARTITIONING_CONTROLS_FLAG = "warehouse-partitioning-controls"

# The most md5 buckets a customer can ask for. More buckets always pass the size check, but past the row count
# each bucket holds about one row, and every later merge touches every bucket.
MAX_USER_PARTITION_COUNT = 1024
# The most partitions a customer's rewrite can write before it stops without a swap. The API bounds a
# numerical width by the row count, which bounds the partitions only for a dense key, and a datetime key
# can hold any range of values. The margin above `MAX_USER_PARTITION_COUNT` lets a table grow after the
# request, and lets a daily layout cover about 11 years.
MAX_USER_REWRITE_PARTITIONS = 4 * MAX_USER_PARTITION_COUNT

# Coarsening gates. The two directions deliberately don't meet: a table is split finer above the budget
# and merged coarser only below an eighth of it, and a coarsen aims at half the budget. So a freshly
# coarsened table has to double before the finer path can claim it, and a freshly split one has to
# shrink eightfold before this path can. Without that gap the controller would hand tables back and
# forth every cooldown.
COARSEN_TRIGGER_DIVISOR = 8
COARSEN_TARGET_DIVISOR = 2
# Below this, fragmentation costs little and a rewrite isn't worth its own risk.
COARSEN_MIN_PARTITIONS = 16
# Let a layout prove itself over a few daily sync cycles before undoing it.
COARSEN_MIN_LAYOUT_AGE_SECONDS = 7 * 24 * 60 * 60
# Longer than the finer path's window: making partitions bigger is the one change that can cause the
# failure it's meant to prevent, so it takes a longer clean run to justify than a split does.
COARSEN_OOM_FREE_DAYS = 14

# Don't repartition the same table more than once a day — the budget has headroom, so a table that
# trips repeatedly should converge over a few daily cycles, not thrash every sync.
REPARTITION_COOLDOWN_SECONDS = 24 * 60 * 60

# Give up (and alert) after this many consecutive failed attempts, at most one per sync run, so a
# permanently-failing table doesn't re-attempt the rewrite on every sync forever.
MAX_REPARTITION_ATTEMPTS = 3

# Reasons `select_repartition_target` gives that describe the table instead of a defect: its data
# carries no key to partition on, or its scheme is already as fine as that scheme goes. The
# controller decided correctly in each case and nobody can act on the result, so these are counted
# on DELTA_REPARTITION_SKIP_TOTAL and reported on `warehouse_repartition_skipped` but never sent to
# error tracking. Every other reason means the schema row disagrees with itself (numerical mode with
# no `partition_size`) or the selector saw a state the caller should have filtered out first
# (`no_partitions`, `within_budget`), which is a bug in us, so it still alerts.
EXPECTED_SKIP_REASONS = frozenset(
    {"unpartitionable_no_keys", "datetime_at_finest_tier", "numerical_cannot_shrink", "hour_tier_needs_oom"}
)

# The skip reason a `manual` table records when its largest partition is over budget, because nothing
# rewrites it until someone repartitions it.
MANUAL_POLICY_OVER_BUDGET = "manual_policy_over_budget"


def target_partition_bytes() -> int:
    return int(getattr(settings, "DATA_WAREHOUSE_TARGET_PARTITION_BYTES", 500_000_000))


# The loader writes these sync types as incremental upserts on the primary key (CDC also upserts, but
# detection excludes it).
KEYED_MERGE_SYNC_TYPES = frozenset(
    {ExternalDataSchema.SyncType.INCREMENTAL, ExternalDataSchema.SyncType.WEBHOOK, ExternalDataSchema.SyncType.XMIN}
)


def merge_target_partition_bytes() -> int:
    return max(
        target_partition_bytes(), int(getattr(settings, "DATA_WAREHOUSE_MERGE_TARGET_PARTITION_BYTES", 2_000_000_000))
    )


def split_budget_bytes(schema: ExternalDataSchema) -> int:
    """The largest partition the size-driven split leaves alone on this table.

    `target_partition_bytes` was sized for the delta-rs MERGE, whose working set grows with the
    partition it merges into. Every keyed upsert now goes through deltalite first, and deltalite's
    peak memory follows the shape of the files it rewrites, not the partition size. On an md5 table
    each upsert touches every partition and rewrites at least one file in each, so a split there
    makes every later merge slower and saves no memory.

    Which engine writes is decided per batch: the delta-rs MERGE runs on a batch that deltalite
    fails, and nothing records that per table. So a keyed-merge table still gets a budget, sized for
    that fallback (`merge_target_partition_bytes`), rather than none. The writer refuses the
    fallback on a partition above the base budget (`target_partition_bytes`) and retries the batch,
    so the larger cap cannot lead to an oversized delta-rs MERGE.
    """
    if schema.sync_type in KEYED_MERGE_SYNC_TYPES:
        return merge_target_partition_bytes()
    return target_partition_bytes()


# A coarsened keyed md5 table aims at this share of the merge budget, not at half of it as other
# tables do. Its partition size costs no merge memory, so the margin only has to keep normal growth from
# sending the table straight back to the size split. A table must grow by a third before that split
# claims it, and the split then waits out the cooldown that the coarsening rewrite starts.
MERGE_COARSEN_TARGET_FRACTION = 0.75


def merge_auto_coarsen_enabled(schema: ExternalDataSchema) -> bool:
    return is_schema_flag_enabled(schema, WAREHOUSE_MERGE_AUTO_COARSEN_FLAG)


def merge_md5_partition_min() -> int:
    return max(1, int(getattr(settings, "DATA_WAREHOUSE_MERGE_MD5_PARTITION_MIN", 4)))


def merge_md5_partition_target() -> int:
    return max(merge_md5_partition_min(), int(getattr(settings, "DATA_WAREHOUSE_MERGE_MD5_PARTITION_TARGET", 8)))


def coarsens_for_merge_parallelism(
    schema: ExternalDataSchema, *, operator_requested: bool, auto_coarsen: bool | None = None
) -> bool:
    """Whether coarsening sizes this table by the merge budget and the md5 partition target.

    Only a keyed md5 table qualifies. Its upserts hash every batch over all partitions, so each
    partition adds at least one rewritten file to every merge, and its partition size costs no merge
    memory (see `split_budget_bytes`). A batch of a datetime or numerical table usually falls in a few
    partitions, so the partition count does not set its merge cost, and the base budget stays.

    The automatic path uses this policy only when the auto coarsen flag is on for the schema. An
    operator nomination always uses it. A caller that already has the flag result passes it as
    `auto_coarsen`, so the flag is evaluated at most once per run. The evaluation is synchronous
    and reads the database, so async callers run this in a thread.
    """
    if schema.sync_type not in KEYED_MERGE_SYNC_TYPES or schema.partition_mode != "md5":
        return False
    if operator_requested:
        return True
    # The automatic path never coarsens a table this fine, so the flag result could not change anything.
    if (schema.partition_count or 0) < COARSEN_MIN_PARTITIONS:
        return False
    return merge_auto_coarsen_enabled(schema) if auto_coarsen is None else auto_coarsen


def coarsen_trigger_budget(
    schema: ExternalDataSchema, *, operator_requested: bool, auto_coarsen: bool | None = None
) -> int:
    """The budget that the coarsening trigger compares the largest partition with."""
    if coarsens_for_merge_parallelism(schema, operator_requested=operator_requested, auto_coarsen=auto_coarsen):
        return merge_target_partition_bytes()
    return target_partition_bytes()


def min_splittable_partition_bytes() -> int:
    """The smallest partition an OOM-triggered split is allowed to produce.

    Derived from the coarsening threshold rather than set independently, so the two directions cannot
    disagree about the same table: anything below this is a layout the coarsening path would want to
    merge back together, and splitting into it would be undoing our own work.

    This is what makes the OOM trigger safe to keep. The OOM signal cannot tell a real kill from a
    deploy or an eviction, so it fires on tables whose partitions were never the problem; requiring the
    result to stay above this floor means the trigger can only act where partition size is a plausible
    cause at all. Splitting below it also multiplies per-partition merge commits, which slows the sync
    that produced the timeouts in the first place.
    """
    return target_partition_bytes() // COARSEN_TRIGGER_DIVISOR


@frozen
class RepartitionTuning:
    """The thresholds the controller applies to one table, resolved from its partitioning policy.

    Fewer, larger partitions make queries read fewer files but make each merge during a sync heavier.
    More, smaller partitions do the opposite. Each policy moves the controller's thresholds along that
    trade-off; `auto` is the behavior every table had before policies existed.
    """

    policy: PartitionPolicy
    # False for `manual`: the controller still measures the table but never stages a target.
    stages_targets: bool = True
    coarsens: bool = True
    # The size split fires above the split budget divided by this.
    split_budget_divisor: int = 1
    # Without it, a size split never moves a datetime table to the hour tier; only an OOM-triggered one does.
    size_split_reaches_hour_tier: bool = True
    coarsen_trigger_divisor: int = COARSEN_TRIGGER_DIVISOR
    coarsen_target_divisor: int = COARSEN_TARGET_DIVISOR
    coarsen_min_reduction_factor: int = COARSEN_MIN_REDUCTION_FACTOR

    def split_budget(self, schema: ExternalDataSchema) -> int:
        return max(1, split_budget_bytes(schema) // self.split_budget_divisor)


AUTO_TUNING = RepartitionTuning(policy=PartitionPolicy.AUTO)

_TUNINGS: dict[str, RepartitionTuning] = {
    PartitionPolicy.AUTO: AUTO_TUNING,
    # A coarsened table may fill the whole budget, so the split path only claims it once it outgrows
    # the budget. The layout age and the cooldown keep the two paths from trading the table back and forth.
    PartitionPolicy.PREFER_QUERY_SPEED: RepartitionTuning(
        policy=PartitionPolicy.PREFER_QUERY_SPEED,
        size_split_reaches_hour_tier=False,
        coarsen_trigger_divisor=2,
        coarsen_target_divisor=1,
        coarsen_min_reduction_factor=2,
    ),
    PartitionPolicy.PREFER_SYNC_SPEED: RepartitionTuning(
        policy=PartitionPolicy.PREFER_SYNC_SPEED, coarsens=False, split_budget_divisor=2
    ),
    PartitionPolicy.MANUAL: RepartitionTuning(policy=PartitionPolicy.MANUAL, stages_targets=False, coarsens=False),
}


def partitioning_controls_enabled(schema: ExternalDataSchema) -> bool:
    return is_schema_flag_enabled(schema, WAREHOUSE_PARTITIONING_CONTROLS_FLAG)


def tuning_for(schema: ExternalDataSchema) -> RepartitionTuning:
    """The tuning for this table's policy, or the auto tuning while the controls flag is off for its team.

    An `auto` table never evaluates the flag. The evaluation is synchronous and reads the database, so
    async callers run this in a thread.
    """
    tuning = _TUNINGS.get(schema.partition_policy)
    if tuning is None or tuning.policy == PartitionPolicy.AUTO:
        return AUTO_TUNING
    if not partitioning_controls_enabled(schema):
        return AUTO_TUNING
    return tuning


def repartition_oom_threshold() -> int:
    return int(getattr(settings, "DATA_WAREHOUSE_REPARTITION_OOM_THRESHOLD", 3))


def repartition_oom_window_days() -> int:
    return int(getattr(settings, "DATA_WAREHOUSE_REPARTITION_OOM_WINDOW_DAYS", 7))


def needs_pre_extraction_detection(schema: ExternalDataSchema) -> bool:
    """Whether to read the live on-disk partition sizes to decide if a repartition is needed.

    We deliberately do NOT gate on the recorded `max_partition_bytes`. That value is only refreshed by
    post-load detection, so for a table whose merge OOMs before post-load it goes stale and can sit far
    below the true partition size — precisely the tables this path exists to rescue (e.g. a partition
    that has since grown to many GB while the recorded value still reads a few hundred MB). Instead,
    whenever the table isn't CDC-excluded, we read the live partition sizes from the Delta log each run
    and let `maybe_flag_for_repartition` judge against the real, current size. The cost is one
    metadata-only Delta-log read per sync.
    """
    return schema.sync_type != ExternalDataSchema.SyncType.CDC


MeasurementPhase = Literal["pre_extraction", "post_load"]

# How many earlier jobs the gate below reads to connect a run to the measurement it relies on. A
# longer run of jobs with no rows costs one measurement and then starts a new chain.
MEASUREMENT_CHAIN_LIMIT = 20


def partition_measurement_holds(
    measurement: dict[str, Any] | None, earlier_jobs: Sequence[tuple[str, str, int | None]]
) -> bool:
    """Whether the recorded measurement still describes the table that is on disk now.

    `earlier_jobs` are the schema's jobs before the current one, newest first, as (id, status, rows
    synced). The measurement holds when the job that took it completed, every job after it completed
    with no rows, and the job itself wrote nothing after the measurement: a post-load measurement is
    after its job's last write, and a pre-extraction one needs that job to have synced no rows.

    Only a healthy measurement counts: one where detection had nothing to act on and nothing that
    time alone can change (see `maybe_flag_for_repartition`). A failed or running job anywhere in the
    chain breaks it. That keeps the on-disk read for a table whose merge runs out of memory, because
    such a job never completes.
    """
    if not measurement or measurement.get("healthy") is not True:
        return False
    measured_job_id = measurement.get("job_id")
    for job_id, status, rows_synced in earlier_jobs:
        if status != ExternalDataJob.Status.COMPLETED:
            return False
        if job_id == measured_job_id:
            return measurement.get("phase") == "post_load" or rows_synced == 0
        if rows_synced != 0:
            return False
    return False


def pre_extraction_measurement_is_redundant(schema: ExternalDataSchema, job: ExternalDataJob) -> bool:
    """Whether the pre-extraction activity can skip its read of the Delta log for this run.

    True only when a new read would give the verdict that the last one gave, which was to do
    nothing. No data reached the table since that measurement (see `partition_measurement_holds`),
    so the partition sizes are the same. The inputs that can change with no write are checked here:
    the budget, an operator nomination, and the count of recent OOM kills. The measurement itself is
    healthy only for a table that the coarsening path cannot pick up as time passes.
    """
    if schema.coarsen_requested is not None:
        return False
    measurement = schema.partition_measurement
    if not measurement or measurement.get("healthy") is not True:
        return False
    if measurement.get("budget") != target_partition_bytes():
        return False
    tuning = tuning_for(schema)
    # A measurement without this key is older than policies, and every table was `auto` then.
    if measurement.get("policy", PartitionPolicy.AUTO) != tuning.policy:
        return False
    if measurement.get("split_budget") != tuning.split_budget(schema):
        return False
    # A measurement without this key is older than the key, and was taken against the base budget.
    if measurement.get("coarsen_budget", measurement.get("budget")) != coarsen_trigger_budget(
        schema, operator_requested=False
    ):
        return False
    # The equality filters are the schema and the team so that `idx_extdatajob_schema_team` serves
    # this read as one index range. An equality filter on a column outside that index, such as the
    # source, makes Postgres read every job the schema has run.
    earlier_jobs = [
        (str(job_id), status, rows_synced)
        for job_id, status, rows_synced in ExternalDataJob.objects.filter(
            team_id=schema.team_id, schema_id=schema.id, created_at__lt=job.created_at
        )
        .order_by("-created_at")
        .values_list("id", "status", "rows_synced")[:MEASUREMENT_CHAIN_LIMIT]
    ]
    if not partition_measurement_holds(measurement, earlier_jobs):
        return False
    # Last: the OOM count can read every team's OOM events, and job creation runs this under a short timeout.
    return (
        schema.is_append
        or ExternalDataSchemaOOMEvent.recent_count(schema, days=repartition_oom_window_days())
        < repartition_oom_threshold()
    )


AUTOMATIC_SPLIT_TRIGGERS = frozenset({"proactive_threshold", "oom_history"})

# A person chose these targets: staff in PostHog Admin, or the customer with "repartition now". The
# rewrite runs whole rather than in slices, and a transient error retries it at once.
OPERATOR_TRIGGERS = frozenset({"admin", "user"})


def is_automatic_split_of_append_table(schema: ExternalDataSchema, trigger_reason: str) -> bool:
    """Whether a queued target is an automatic split of an append table. An operator target is not."""
    return schema.is_append and trigger_reason in AUTOMATIC_SPLIT_TRIGGERS


def is_stale_size_split(schema: ExternalDataSchema, trigger_reason: str) -> bool:
    """Whether a queued target is a size split that the current merge budget no longer needs."""
    # A marker queued before the merge budget rose uses the old, smaller target.
    return (
        trigger_reason == "proactive_threshold"
        and schema.sync_type in KEYED_MERGE_SYNC_TYPES
        and schema.max_partition_bytes is not None
        and schema.max_partition_bytes <= tuning_for(schema).split_budget(schema)
    )


def repartition_activity_has_work(schema: ExternalDataSchema, job: ExternalDataJob) -> bool:
    """Whether the pre-extraction repartition activity would do more than log and return.

    The workflow uses this to skip scheduling the activity, so it must say True whenever the activity
    itself would go past its own fast no-op path: a queued rewrite or staged swap to drive, or a table
    that needs measuring on disk. A pending corruption revive makes the activity stand down before any
    of that, so it is a no-op here too. So is a table whose last measurement still holds, which the
    activity checks with the same function. A failed check says True, so the activity measures.
    """
    if schema.delta_revive_required is not None:
        return False
    if schema.repartition_swap is not None or schema.repartition_pending is not None:
        return True
    if not needs_pre_extraction_detection(schema):
        return False
    try:
        return not pre_extraction_measurement_is_redundant(schema, job)
    except Exception:
        # Job creation queries again after this, so drop a connection the failed query left broken.
        close_old_connections()
        return True


def is_repartition_hold_enabled(schema: ExternalDataSchema) -> bool:
    return is_schema_flag_enabled(schema, WAREHOUSE_REPARTITION_HOLD_FLAG)


def repartition_import_hold_reason(
    schema: ExternalDataSchema, logger: FilteringBoundLogger
) -> Literal["swap_staged", "rewrite_converging"] | None:
    """Why an in-flight repartition holds this schema's import, or None when it does not.

    Two situations hold the import. A staged swap holds it unconditionally, because the table's
    on-disk partition layout is mid-change and merging across that is data corruption, not staleness.
    A converging rewrite holds it only when the schema opted in and its checkpoint is fresh enough to
    be worth waiting for; the flag is checked second so a schema without it never pays for the
    evaluation, and a flag lookup that throws leaves the import running — pausing a customer's
    ingestion is the more expensive way to be wrong.

    Side-effect free, because the scheduled full refresh defers on the same answer. The two must not
    drift: a refresh run skips the repartition activity, so a refresh that proceeds while the import
    is held never wipes the table.
    """
    swap = schema.repartition_swap
    if swap and swap.get("state") == "ready":
        # The rewrite may already have re-bucketed the data in S3 while the schema row still holds the
        # old settings. The merge computes each row's `_ph_partition_key` from those settings and
        # scopes its predicate to `target._ph_partition_key = '<partition>'`, so under that mismatch
        # nothing matches and every fetched row inserts instead of upserting — the whole incremental
        # lookback window duplicated, with the job still reporting Completed. The repartition activity
        # runs ahead of the import on every sync and resolves the marker, so waiting costs one run's
        # freshness. Not behind the hold rollout flag: that flag trades freshness for a rewrite that
        # can finish, and this trades it for not corrupting the table.
        return "swap_staged"

    if not schema.repartition_holds_import:
        return None
    try:
        if not is_repartition_hold_enabled(schema):
            return None
    except Exception:
        logger.warning("Could not evaluate the repartition hold flag; importing", exc_info=True)
        return None
    return "rewrite_converging"


def base_event_props(schema: ExternalDataSchema, source: ExternalDataSource, job_id: str | None) -> dict[str, Any]:
    return {
        "team_id": schema.team_id,
        "schema_id": str(schema.id),
        "source_id": str(schema.source_id),
        "source_type": source.source_type,
        "resource_name": schema.name,
        "job_id": str(job_id) if job_id else None,
        "partition_mode": schema.partition_mode,
        "partition_format": schema.partition_format,
        "partition_count": schema.partition_count,
        "partition_size": schema.partition_size,
        "partitioning_keys": schema.partitioning_keys,
    }


_HISTORY_STATUS_BY_EVENT: dict[str, RepartitionStatus] = {
    "warehouse_repartition_flagged": RepartitionStatus.FLAGGED,
    "warehouse_repartition_started": RepartitionStatus.RUNNING,
    "warehouse_repartition_completed": RepartitionStatus.COMPLETED,
    "warehouse_repartition_skipped": RepartitionStatus.SKIPPED,
    "warehouse_repartition_failed": RepartitionStatus.FAILED,
}


def _scheme_from_props(props: dict[str, Any], suffix: str, keys: Any) -> PartitionScheme:
    mode = props.get(f"partition_mode{suffix}")
    return PartitionScheme(
        mode=mode,
        format=props.get(f"partition_format{suffix}"),
        count=props.get(f"partition_count{suffix}"),
        size=props.get(f"partition_size{suffix}"),
        keys=tuple(keys) if isinstance(keys, list | tuple) else None,
    )


def repartition_transition_from_props(
    status: RepartitionStatus, props: dict[str, Any], *, requested_by_id: int | None = None
) -> RepartitionTransition:
    has_before = "partition_mode_before" in props
    has_after = "partition_mode_after" in props
    # A completed rewrite reports both schemes explicitly, and by then the schema row already holds the
    # new keys. Every other step reports the schema as it is, which is the scheme before the rewrite.
    if has_before:
        scheme_before = _scheme_from_props(props, "_before", None)
        scheme_after = _scheme_from_props(props, "_after", props.get("partitioning_keys")) if has_after else None
    else:
        scheme_before = _scheme_from_props(props, "", props.get("partitioning_keys"))
        scheme_after = _scheme_from_props(props, "_after", props.get("partition_keys_after")) if has_after else None
    error_type = props.get("error_type") or props.get("reason")
    return RepartitionTransition(
        team_id=int(props["team_id"]),
        schema_id=str(props["schema_id"]),
        job_id=props.get("job_id"),
        status=status,
        trigger_reason=props.get("trigger_reason"),
        requested_by_id=requested_by_id,
        scheme_before=scheme_before,
        scheme_after=scheme_after,
        max_partition_bytes_before=props.get("max_partition_bytes_before"),
        rows_rewritten=props.get("row_count") if status == RepartitionStatus.COMPLETED else None,
        duration_seconds=props.get("duration_seconds"),
        error_type=str(error_type) if error_type is not None else None,
    )


def record_repartition_history(
    status: RepartitionStatus, props: dict[str, Any], *, requested_by_id: int | None = None
) -> None:
    """Upsert the history row for this step. Never raises: the history must not fail a sync."""
    try:
        ExternalDataSchemaRepartition.record_transition(
            repartition_transition_from_props(status, props, requested_by_id=requested_by_id)
        )
    except Exception as e:
        LOGGER.warning(
            "repartition: could not record repartition history",
            schema_id=props.get("schema_id"),
            status=status,
            exc_info=True,
        )
        capture_exception(e)


def capture_repartition_event(event: str, props: dict[str, Any], *, requested_by_id: int | None = None) -> None:
    """Report one repartition step as a PostHog event, and record it in the schema's repartition history."""
    status = _HISTORY_STATUS_BY_EVENT.get(event)
    if status == RepartitionStatus.SKIPPED and props.get("terminal") is False:
        # The pending marker survives a stand-down and a later run resumes the rewrite, so the row goes back
        # to queued and that run continues it.
        record_repartition_history(
            RepartitionStatus.FLAGGED,
            {k: v for k, v in props.items() if k not in ("reason", "error_type")},
            requested_by_id=requested_by_id,
        )
    elif status is not None:
        record_repartition_history(status, props, requested_by_id=requested_by_id)
    posthoganalytics.capture(distinct_id=get_machine_id(), event=event, properties=props)


def cooldown_seconds_remaining(schema: ExternalDataSchema) -> float:
    """Seconds until the per-table repartition cooldown expires; 0 when no cooldown is active."""
    last = schema.last_repartition_at
    if not last:
        return 0.0
    try:
        last_dt = parser.parse(last)
    except (ValueError, TypeError):
        return 0.0
    return max(0.0, REPARTITION_COOLDOWN_SECONDS - (timezone.now() - last_dt).total_seconds())


def _seconds_since_last_repartition(schema: ExternalDataSchema) -> float | None:
    """Age of the current layout, or None when this controller never rewrote the table."""
    last = schema.last_repartition_at
    if not last:
        return None
    try:
        last_dt = parser.parse(last)
    except (ValueError, TypeError):
        return None
    return (timezone.now() - last_dt).total_seconds()


async def maybe_flag_for_coarsening(
    schema: ExternalDataSchema,
    source: ExternalDataSource,
    job: ExternalDataJob,
    partition_bytes: dict[str | None, int],
    recent_oom_count: int,
    logger: FilteringBoundLogger,
    *,
    max_bytes: int,
    auto_coarsen: bool | None = None,
    tuning: RepartitionTuning = AUTO_TUNING,
) -> None:
    """Flag an over-fragmented table to be rebuilt into fewer, larger partitions.

    The counterpart to the finer path, for tables that ended up split far below what memory safety
    needs, most of them by that path reacting to failures partition size never caused. Thousands of
    tiny partitions mean thousands of per-partition merge commits, which is its own way to make a sync
    slow enough to look like the problem the split was meant to solve.

    The gates below split into two kinds, and only one kind is overridable. The *policy* gates decide
    whether a table is worth touching unprompted; an operator who has nominated a table through
    `stage_warehouse_coarsening` has already made that call, so a nomination skips them. The *safety*
    check is `select_coarsen_target`, which measures the live layout and refuses any target that would
    not fit the budget. Nothing overrides that, so a nomination can only ever be a no-op.

    A keyed md5 table can use the merge budget and the md5 partition target instead of the base
    budget (see `coarsens_for_merge_parallelism`). The safety check then uses that budget too.

    The table's partitioning policy (see `RepartitionTuning`) sets the trigger, the target and the
    minimum reduction. A policy that never coarsens wins over an operator nomination too: the customer
    chose it for this table.

    Ordered cheapest first — in-memory shape gates, then the in-memory selector, then the database.
    Post-load detection runs this
    for every within-budget table on every sync, so anything before the selector is fleet-wide cost,
    and most tables that pass the shape gates sit at the coarsest tier where the selector refuses.

    Called from `maybe_flag_for_repartition` on its healthy branch and on its floor-blocked branch
    (OOM history present but partitions too small to split — the over-split backlog's exact state, and
    the only route by which a nominated table there is evaluated). Never raises (the caller swallows).
    """
    measured_partitions = len(partition_bytes)

    def _decline(reason: str) -> None:
        # Every gate below returns silently, so without this "the rollout stalled" and "nothing was
        # eligible" look identical from outside. A counter rather than an event because this runs on
        # every table on every sync.
        DELTA_COARSEN_DECLINE_TOTAL.labels(reason=reason).inc()

    # Never fight a rewrite that is already staged or mid-swap, however the evaluation was prompted.
    if schema.repartition_pending is not None or schema.repartition_swap is not None:
        return

    requested = schema.coarsen_requested
    if not tuning.coarsens:
        if requested is not None:
            # Left set, the nomination would force a Delta-log measurement on every sync forever.
            await asyncio.to_thread(schema.clear_coarsen_requested)
            return _decline("policy_never_coarsens")
        return
    merge_policy = await asyncio.to_thread(
        coarsens_for_merge_parallelism, schema, operator_requested=requested is not None, auto_coarsen=auto_coarsen
    )
    budget = coarsen_trigger_budget(schema, operator_requested=requested is not None, auto_coarsen=merge_policy)
    if requested is None:
        # Below these two the table is not over-fragmented at all, so returning before `_decline`
        # keeps the metric scoped to the population the rollout is about.
        if measured_partitions < COARSEN_MIN_PARTITIONS:
            return
        if max_bytes * tuning.coarsen_trigger_divisor > budget:
            return
        # Cheap short-circuit on the count the caller already has: it covers the split trigger's
        # shorter window, so the authoritative gate over `COARSEN_OOM_FREE_DAYS` is
        # `blocks_coarsening` further down.
        if recent_oom_count > 0:
            return _decline("oom_history_recent")
        layout_age = _seconds_since_last_repartition(schema)
        if layout_age is not None and layout_age < COARSEN_MIN_LAYOUT_AGE_SECONDS:
            return _decline("layout_too_young")

    if merge_policy:
        target, reason = await asyncio.to_thread(
            select_coarsen_target,
            schema,
            partition_bytes,
            int(budget * MERGE_COARSEN_TARGET_FRACTION),
            min_md5_count=merge_md5_partition_min(),
            preferred_md5_count=merge_md5_partition_target(),
            min_reduction_factor=tuning.coarsen_min_reduction_factor,
        )
    else:
        target, reason = await asyncio.to_thread(
            select_coarsen_target,
            schema,
            partition_bytes,
            budget // tuning.coarsen_target_divisor,
            min_reduction_factor=tuning.coarsen_min_reduction_factor,
        )
    if requested is not None and target is None:
        # Consume a refused nomination now: leaving it set would re-evaluate the same table every sync,
        # and a table the selector refuses today will refuse again until its data changes. A *selected*
        # target keeps the nomination until the pending write lands (below), so a crash between the two
        # writes loses nothing; the leftover marker is then cleared by the next evaluation.
        await asyncio.to_thread(schema.clear_coarsen_requested)

    if target is None:
        # INFO only for an operator, who is waiting on the outcome of a nomination; the automatic path
        # lands here on every sync of every coarsest-tier table, which at INFO would flood the Syncs UI.
        log = logger.ainfo if requested is not None else logger.adebug
        await log(
            f"repartition: no coarser layout applies schema_id={schema.id} reason={reason} "
            f"operator_requested={requested is not None} max_partition_bytes={max_bytes} "
            f"partition_count={measured_partitions}",
            schema_id=str(schema.id),
            reason=reason,
            operator_requested=requested is not None,
            max_partition_bytes=max_bytes,
            partition_count=measured_partitions,
        )
        return _decline(reason)

    if requested is None:
        # Classified, not raw: a nightly restart that kills a hundred unrelated schemas says nothing
        # about any of their merges, and blocking on it would withhold coarsening from all of them.
        if await asyncio.to_thread(ExternalDataSchemaOOMEvent.blocks_coarsening, schema, days=COARSEN_OOM_FREE_DAYS):
            return _decline("oom_within_free_window")

    # Distinct reason for a nominated rewrite, the same way an admin-staged one is distinguishable, so
    # the backlog pass can be tracked separately from what the controller does on its own.
    trigger_reason = "coarsening_requested" if requested is not None else "coarsening"
    pending = {**target.to_dict(), "trigger_reason": trigger_reason, "attempts": 0}
    await asyncio.to_thread(schema.set_repartition_pending, pending)
    if requested is not None:
        # Only after the pending write: consuming the nomination first would lose it to a crash between
        # the two writes, and nothing would ever restore it.
        await asyncio.to_thread(schema.clear_coarsen_requested)

    props = base_event_props(schema, source, str(job.id))
    props.update(
        {
            "max_partition_bytes_before": max_bytes,
            "trigger_reason": trigger_reason,
            "measured_partition_count_before": measured_partitions,
            "partition_mode_after": target.partition_mode or "auto",
            "partition_format_after": target.partition_format,
            "partition_count_after": target.partition_count,
            "partition_size_after": target.partition_size,
            "partition_keys_after": target.partition_keys,
        }
    )
    await asyncio.to_thread(capture_repartition_event, "warehouse_repartition_flagged", props)
    await logger.ainfo(
        f"repartition: flagged for coarsening on the next run schema_id={schema.id} "
        f"max_partition_bytes={max_bytes} partition_count={measured_partitions} "
        f"target_mode={target.partition_mode} target_format={target.partition_format} "
        f"target_count={target.partition_count} target_size={target.partition_size}",
        schema_id=str(schema.id),
        max_partition_bytes=max_bytes,
        partition_count=measured_partitions,
        target_mode=target.partition_mode,
        target_format=target.partition_format,
        target_count=target.partition_count,
        target_size=target.partition_size,
    )


def _manual_over_budget_already_recorded(schema: ExternalDataSchema) -> bool:
    latest = (
        ExternalDataSchemaRepartition.objects.for_team(schema.team_id)
        .filter(schema_id=schema.id)
        .order_by("-created_at")
        .values_list("status", "error_type")
        .first()
    )
    return latest == (RepartitionStatus.SKIPPED, MANUAL_POLICY_OVER_BUDGET)


async def _record_manual_over_budget(
    schema: ExternalDataSchema,
    source: ExternalDataSource,
    job: ExternalDataJob,
    max_bytes: int,
    logger: FilteringBoundLogger,
) -> None:
    """Report once that a `manual` table outgrew the budget, so its history shows why nothing changed.

    Only the first measurement over budget is reported. Later ones would add a row on every sync.
    """
    if await asyncio.to_thread(_manual_over_budget_already_recorded, schema):
        return
    props = base_event_props(schema, source, str(job.id))
    props.update({"max_partition_bytes_before": max_bytes, "reason": MANUAL_POLICY_OVER_BUDGET})
    await asyncio.to_thread(capture_repartition_event, "warehouse_repartition_skipped", props)
    await logger.ainfo(
        f"repartition: largest partition is over budget, but the table's partitioning policy is manual "
        f"schema_id={schema.id} max_partition_bytes={max_bytes}",
        schema_id=str(schema.id),
        max_partition_bytes=max_bytes,
    )


async def maybe_flag_for_repartition(
    schema: ExternalDataSchema,
    source: ExternalDataSource,
    job: ExternalDataJob,
    delta_table: deltalake.DeltaTable,
    logger: FilteringBoundLogger,
    *,
    phase: MeasurementPhase = "pre_extraction",
) -> None:
    """Measure partition sizes and, if over budget, record a `repartition_pending` target.

    Always records `max_partition_bytes` for observability (even when the table is in cooldown). The
    rewrite itself happens on the next run. Never raises — detection must not break post-load.

    The measurement is recorded with the job, the `phase`, the policy and the verdict, so the next run
    can tell whether it still describes the table (see `partition_measurement_holds`).

    The table's partitioning policy sets the thresholds (see `RepartitionTuning`). A `manual` table is
    measured as any other, but nothing is staged for it.
    """
    try:
        # A table pending a corruption revive must heal before it's rewritten — flagging it here would
        # re-arm the revive loop after the heal clears the marker. Skip; the healed table is evaluated
        # normally on a later run.
        if schema.delta_revive_required is not None:
            await logger.adebug(
                f"repartition: skipped detection, table pending corruption revive schema_id={schema.id}",
                schema_id=str(schema.id),
            )
            return

        partition_bytes = await asyncio.to_thread(measure_partition_bytes, delta_table)
        if not partition_bytes:
            await logger.adebug(
                f"repartition: skipped, no partition measurements in the delta log schema_id={schema.id}",
                schema_id=str(schema.id),
            )
            return

        max_bytes = max(partition_bytes.values())

        tuning = await asyncio.to_thread(tuning_for, schema)
        budget = target_partition_bytes()
        # The budget bounds the working set of a merge, and an append sync never merges: it adds new
        # files and reads no partition. So neither split trigger applies to an append table, and a
        # split only rewrites every row for no gain. Coarsening still applies, because fewer files
        # make reads of the table cheaper.
        split_applies = not schema.is_append
        # The size trigger only. The OOM trigger, its floor and coarsening stay on `budget`.
        size_split_budget = tuning.split_budget(schema)
        over_budget = split_applies and max_bytes > size_split_budget

        # Hybrid trigger: a table that has actually OOM'd repeatedly is repartitioned even when its
        # largest partition looks within budget — the compressed at-rest size under-counts the merge's
        # real working set (e.g. wide nested-JSON columns that decompress far more than typical data).
        # Only query the OOM log when the size check didn't already trip: an over-budget table
        # repartitions regardless, so the count would only feed observability props there — skip the
        # per-sync indexed COUNT for it and report 0.
        # A policy whose size split stops above the hour tier still needs the count on an over-budget
        # table, because only repeated OOMs let it reach the hour tier.
        needs_oom_count = not over_budget or not tuning.size_split_reaches_hour_tier
        if not needs_oom_count or not split_applies or not tuning.stages_targets:
            oom_count = 0
            oom_triggered = False
        else:
            oom_count = await asyncio.to_thread(
                ExternalDataSchemaOOMEvent.recent_count, schema, days=repartition_oom_window_days()
            )
            oom_triggered = oom_count >= repartition_oom_threshold()

        # A table with this shape is one that the coarsening path evaluates on each run, and its
        # gates open with time (layout age, days without an OOM). Such a table is never healthy, so
        # the next run measures it again.
        nominated = schema.coarsen_requested is not None
        auto_coarsen = await asyncio.to_thread(coarsens_for_merge_parallelism, schema, operator_requested=nominated)
        coarsen_budget = coarsen_trigger_budget(schema, operator_requested=nominated, auto_coarsen=auto_coarsen)
        coarsen_candidate = (
            tuning.coarsens
            and len(partition_bytes) >= COARSEN_MIN_PARTITIONS
            and max_bytes * tuning.coarsen_trigger_divisor <= coarsen_budget
        )
        await asyncio.to_thread(
            schema.record_partition_measurement,
            max_bytes,
            {
                "job_id": str(job.id),
                "phase": phase,
                "budget": budget,
                "split_budget": size_split_budget,
                "coarsen_budget": coarsen_budget,
                "policy": tuning.policy,
                "healthy": not over_budget and not oom_triggered and not coarsen_candidate,
            },
        )

        if not tuning.stages_targets:
            if over_budget:
                await _record_manual_over_budget(schema, source, job, max_bytes, logger)
            if nominated:
                await asyncio.to_thread(schema.clear_coarsen_requested)
            return

        if not over_budget and not oom_triggered:
            verdict = "within budget and no repeated OOMs" if split_applies else "append table, a split does not apply"
            await logger.adebug(
                f"repartition: not needed, {verdict} schema_id={schema.id} "
                f"max_partition_bytes={max_bytes} budget_bytes={size_split_budget} recent_oom_count={oom_count} "
                f"partition_count={len(partition_bytes)}",
                schema_id=str(schema.id),
                max_partition_bytes=max_bytes,
                budget_bytes=size_split_budget,
                recent_oom_count=oom_count,
                partition_count=len(partition_bytes),
            )
            await maybe_flag_for_coarsening(
                schema,
                source,
                job,
                partition_bytes,
                oom_count,
                logger,
                max_bytes=max_bytes,
                auto_coarsen=auto_coarsen,
                tuning=tuning,
            )
            return

        # An OOM-triggered split targets roughly half the current largest partition (see `split_budget`
        # below). Refuse when that result would fall under the floor: partition size cannot be what is
        # killing a table whose partitions are already that small, and without this guard oom_history
        # drives the scheme finer tier by tier until it bottoms out (e.g. datetime at hour) and then
        # re-measures and re-emits the skip on every cooldown expiry forever.
        split_budget = size_split_budget if over_budget else max(1, max_bytes // 2)
        floor = min_splittable_partition_bytes()
        if not over_budget and split_budget < floor:
            await logger.adebug(
                f"repartition: OOM history present but a split would produce partitions under the floor, "
                f"so partitioning is not the cause, leaving layout alone schema_id={schema.id} "
                f"max_partition_bytes={max_bytes} split_budget_bytes={split_budget} floor_bytes={floor} "
                f"budget_bytes={budget} recent_oom_count={oom_count}",
                schema_id=str(schema.id),
                max_partition_bytes=max_bytes,
                split_budget_bytes=split_budget,
                floor_bytes=floor,
                budget_bytes=budget,
                recent_oom_count=oom_count,
            )
            # A table blocked here has OOM history *and* partitions too small to split, which is the
            # exact state the over-split backlog is in. Evaluate coarsening rather than returning: the
            # automatic path still refuses it on the same OOM history, but an operator nomination gets
            # its chance, and this is the only route by which a nominated table reaches coarsening at
            # all once its OOM count crosses the split threshold.
            await maybe_flag_for_coarsening(
                schema, source, job, partition_bytes, oom_count, logger, max_bytes=max_bytes, tuning=tuning
            )
            return

        trigger_reason = "proactive_threshold" if over_budget else "oom_history"

        if schema.coarsen_requested is not None:
            # The table needs the opposite direction, so the nomination is moot — and left set it would
            # force a Delta-log measurement on every sync forever, since nothing else consumes it here.
            await asyncio.to_thread(schema.clear_coarsen_requested)
            await logger.ainfo(
                f"repartition: coarsening nomination cleared, table needs a finer layout instead "
                f"schema_id={schema.id} trigger_reason={trigger_reason} max_partition_bytes={max_bytes}",
                schema_id=str(schema.id),
                trigger_reason=trigger_reason,
                max_partition_bytes=max_bytes,
            )

        if schema.repartition_pending is not None:
            await logger.adebug(
                f"repartition: needs repartition (trigger_reason={trigger_reason}) but already queued for the next "
                f"run schema_id={schema.id} max_partition_bytes={max_bytes} budget_bytes={budget} "
                f"repartition_pending={schema.repartition_pending}",
                schema_id=str(schema.id),
                trigger_reason=trigger_reason,
                max_partition_bytes=max_bytes,
                budget_bytes=budget,
                repartition_pending=schema.repartition_pending,
            )
            return

        cooldown_remaining = cooldown_seconds_remaining(schema)
        if cooldown_remaining > 0:
            await logger.adebug(
                f"repartition: needs repartition (trigger_reason={trigger_reason}) but skipped, in post-repartition "
                f"cooldown schema_id={schema.id} max_partition_bytes={max_bytes} budget_bytes={budget} "
                f"last_repartition_at={schema.last_repartition_at} cooldown_seconds_remaining={int(cooldown_remaining)}",
                schema_id=str(schema.id),
                trigger_reason=trigger_reason,
                max_partition_bytes=max_bytes,
                budget_bytes=budget,
                last_repartition_at=schema.last_repartition_at,
                cooldown_seconds_remaining=int(cooldown_remaining),
            )
            return

        # `split_budget` was computed with the floor check above: an over-budget table targets its size
        # budget, while an OOM-triggered one targets roughly half its current largest partition to force
        # a meaningfully finer scheme (md5 grows buckets, numerical halves the row-size, datetime steps
        # one tier finer).
        target, reason = select_repartition_target(
            schema,
            partition_bytes,
            split_budget,
            allow_hour_tier=tuning.size_split_reaches_hour_tier or oom_triggered,
        )
        if target is None:
            # Needs repartition but nothing finer to do (datetime at hour, numerical can't shrink, unpartitionable).
            # `reason` is reported on the metric + event so a skipped table is diagnosable.
            DELTA_REPARTITION_SKIP_TOTAL.labels(reason=reason).inc()
            props = base_event_props(schema, source, str(job.id))
            props.update(
                {
                    "max_partition_bytes_before": max_bytes,
                    "reason": reason,
                    "trigger_reason": trigger_reason,
                    "recent_oom_count": oom_count,
                }
            )
            await asyncio.to_thread(capture_repartition_event, "warehouse_repartition_skipped", props)
            await logger.adebug(
                f"repartition: needs repartition but skipped, no finer partitioning target available "
                f"schema_id={schema.id} reason={reason} max_partition_bytes={max_bytes} budget_bytes={budget} "
                f"partition_mode={schema.partition_mode} partition_format={schema.partition_format} "
                f"partition_count={len(partition_bytes)}",
                schema_id=str(schema.id),
                reason=reason,
                max_partition_bytes=max_bytes,
                budget_bytes=budget,
                partition_mode=schema.partition_mode,
                partition_format=schema.partition_format,
                partition_count=len(partition_bytes),
            )
            if reason not in EXPECTED_SKIP_REASONS:
                capture_exception(Exception(f"Repartition needed but skipped for schema {schema.id}: {reason}"))
            # Engage the cooldown even though no rewrite happened: the trigger (over budget or repeated
            # OOMs) is still true next sync and the table's scheme can't go finer, so without this we
            # re-measure and re-emit the skip event on every 5-minute sync forever. The
            # cooldown re-evaluates at most daily; a real change to the table clears it via a later
            # successful repartition.
            await asyncio.to_thread(schema.stamp_last_repartition_at)
            return

        pending = {**target.to_dict(), "trigger_reason": trigger_reason, "attempts": 0}
        await asyncio.to_thread(schema.set_repartition_pending, pending)

        props = base_event_props(schema, source, str(job.id))
        props.update(
            {
                "max_partition_bytes_before": max_bytes,
                "trigger_reason": trigger_reason,
                "recent_oom_count": oom_count,
                # An unpartitioned table's target has mode None ("enable partitioning, auto-detect
                # the scheme on the first rewrite batch"). Emit an explicit "auto" so dashboards can
                # render the target scheme instead of a null — half of all flagged events are this
                # case, and a null here NULL-poisons any string built from the scheme properties.
                "partition_mode_after": target.partition_mode or "auto",
                "partition_format_after": target.partition_format,
                "partition_count_after": target.partition_count,
                "partition_size_after": target.partition_size,
                "partition_keys_after": target.partition_keys,
            }
        )
        await asyncio.to_thread(capture_repartition_event, "warehouse_repartition_flagged", props)
        await logger.adebug(
            f"repartition: flagged for next run schema_id={schema.id} max_partition_bytes={max_bytes} "
            f"budget_bytes={budget} target_mode={target.partition_mode} target_format={target.partition_format} "
            f"target_count={target.partition_count} target_size={target.partition_size}",
            schema_id=str(schema.id),
            max_partition_bytes=max_bytes,
            budget_bytes=budget,
            target_mode=target.partition_mode,
            target_format=target.partition_format,
            target_count=target.partition_count,
            target_size=target.partition_size,
        )
    except Exception as e:
        # Detection is best-effort; never fail post-load over it. `record_partition_measurement` and
        # the other DB writes above can hit a transient app-DB blip (pgbouncer pooler drop, or its
        # server_login_retry cooldown outliving retry_on_db_connection_drop's single retry) — the
        # same class of noise `_maybe_flag_pre_extraction` (repartition_table.py) already filters
        # out with this same classifier, so this best-effort detection function should too.
        if is_transient_maintenance_error(e):
            await logger.awarning(
                f"repartition: detection failed with a transient infra error schema_id={schema.id}",
                schema_id=str(schema.id),
            )
            return
        await logger.aexception(f"repartition: detection failed schema_id={schema.id}", schema_id=str(schema.id))
        capture_exception(e)
