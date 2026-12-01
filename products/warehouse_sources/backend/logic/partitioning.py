"""Partitioning of one warehouse table: staging a repartition, and reading its history.

Staff in PostHog Admin and customers through the API stage a repartition through `stage_repartition`,
so both paths validate the scheme and check the partition budget the same way.
"""

import math
import time
import statistics
import dataclasses
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, assert_never, cast, get_args

from django.core.cache import cache
from django.db.models import Q

import deltalake
import structlog

from posthog.dataclasses import frozen
from posthog.temporal.common.client import sync_connect
from posthog.temporal.utils import ExternalDataWorkflowInputs

from products.data_warehouse.backend.facade.api import pause_external_data_schedule, unpause_external_data_schedule
from products.warehouse_sources.backend.ad_hoc_sync import is_schedule_paused, start_external_data_workflow
from products.warehouse_sources.backend.facade.contracts import (
    MAX_PARTITIONING_KEYS,
    RepartitionRefusal,
    RepartitionRequest,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    PartitionPolicy,
    request_manual_runs,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.models.repartition_history import (
    ExternalDataSchemaRepartition,
    RepartitionStatus,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import (
    build_delta_table_uri,
    delta_storage_options,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition import (
    DATETIME_FORMAT_TIERS,
    measure_partition_bytes,
    simulate_datetime_coarsening,
    simulate_modulo_coarsening,
    simulate_numerical_coarsening,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
    MAX_USER_PARTITION_COUNT,
    WAREHOUSE_PARTITIONING_CONTROLS_FLAG,
    base_event_props,
    capture_repartition_event,
    cooldown_seconds_remaining,
    split_budget_bytes,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_loaded_team_flag_enabled
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import (
    PartitionFormat,
    PartitionMode,
)

if TYPE_CHECKING:
    from posthog.models import Team

logger = structlog.get_logger(__name__)

# Source of truth lives in pipeline.typings. Re-deriving here keeps the choices in sync if a new format or mode is
# ever added.
PARTITION_FORMAT_CHOICES: tuple[str, ...] = get_args(PartitionFormat)
PARTITION_MODE_CHOICES: tuple[str, ...] = get_args(PartitionMode)

RepartitionTrigger = Literal["admin", "user"]

# The history the API returns, newest first. Older rows stay in the table.
HISTORY_LIMIT = 50
# The jobs the sync stats read, newest first, so one busy table cannot make the request slow.
SYNC_STATS_JOB_LIMIT = 2000
# How long a request reuses the partition sizes an earlier request read from the Delta log. A completed sync
# or repartition changes the cache key, so new data never reads a stale size.
LIVE_PARTITION_BYTES_CACHE_SECONDS = 10 * 60


def partitioning_controls_enabled_for_team(team: "Team") -> bool:
    """Whether the team can choose partitioning policies and repartition tables. Reads no row."""
    return is_loaded_team_flag_enabled(team, WAREHOUSE_PARTITIONING_CONTROLS_FLAG)


@frozen
class StagedRepartition:
    label: str
    target: dict[str, Any]


@frozen
class RepartitionOutcome:
    """What `stage_repartition` did. `refusal` is None when the target was staged."""

    message: str
    refusal: RepartitionRefusal | None = None
    workflow_id: str | None = None
    run_started: bool = False
    # The table's policy after the request, set when the target was staged.
    partition_policy: str | None = None

    @property
    def ok(self) -> bool:
        return self.refusal is None


class _Refused(Exception):
    def __init__(self, refusal: RepartitionRefusal, message: str) -> None:
        super().__init__(message)
        self.refusal = refusal
        self.message = message


def build_repartition_target(
    schema: ExternalDataSchema, request: RepartitionRequest, *, trigger_reason: RepartitionTrigger
) -> StagedRepartition | str:
    """The `repartition_pending` target for the request, or why the request cannot be used."""
    # Mode falls back to the schema's current mode for a pure in-place repartition, and must resolve to a known
    # mode: the pipeline picks one on the first sync, so before that the caller chooses.
    new_mode = request.partition_mode or schema.partition_mode
    if new_mode not in PARTITION_MODE_CHOICES:
        return (
            f"Invalid partition_mode: {new_mode!r}. Choose one of {', '.join(PARTITION_MODE_CHOICES)} "
            "(or run a sync first so the pipeline picks one)."
        )
    new_mode = cast(PartitionMode, new_mode)
    mode_changed = new_mode != schema.partition_mode

    # `staged` is only a validated carrier of the chosen knobs for the pending target below.
    staged: dict[str, Any] = {"partition_mode_override": new_mode}
    label_bits: list[str] = []
    if mode_changed:
        label_bits.append(f"partition_mode: {schema.partition_mode!r} → {new_mode!r}")

    # Keys are optional: omitting them keeps the existing keys (in-place repartition). When switching INTO
    # datetime or numerical they are required, because the existing composite PK is usually unsuitable for
    # single-column bucketing.
    keys = list(request.partitioning_keys)
    if len(keys) > MAX_PARTITIONING_KEYS:
        return f"Choose at most {MAX_PARTITIONING_KEYS} partitioning keys."
    seen: set[str] = set()
    duplicates: list[str] = []
    for key in keys:
        # Column lookups ignore case, so `ID` and `id` name the same column.
        if key.lower() in seen:
            duplicates.append(key)
        seen.add(key.lower())
    if duplicates:
        return f"Each partitioning key must be a different column. Remove the repeated keys: {', '.join(duplicates)}."
    if trigger_reason == "user" and keys:
        unknown = _unknown_columns(schema, keys)
        if unknown:
            return f"Unknown partitioning key(s): {', '.join(unknown)}. Choose columns of the synced table."
        masked = {str(column).lower() for column in schema.masked_columns or []}
        masked_keys = [key for key in keys if key.lower() in masked]
        if masked_keys:
            return f"Masked columns can't be partitioning keys: {', '.join(masked_keys)}."

    if new_mode == "datetime":
        if keys:
            if len(keys) != 1:
                return (
                    "datetime mode needs exactly one partitioning key — the date/timestamp "
                    "column to bucket on (e.g. action_date)."
                )
            staged["partitioning_keys_override"] = keys
            label_bits.append(f"keys={keys}")
        elif mode_changed:
            return (
                "Switching to datetime needs exactly one partitioning key — the date/timestamp "
                "column to bucket on (e.g. action_date)."
            )
        if request.partition_format not in PARTITION_FORMAT_CHOICES:
            return f"Invalid partition_format: {request.partition_format!r}."
        # partition_format already survives the reset and is read directly by the pipeline.
        staged["partition_format"] = request.partition_format
        label_bits.append(f"format={request.partition_format!r}")
    elif new_mode == "numerical":
        if keys:
            if len(keys) != 1:
                return "numerical mode needs exactly one integer partitioning key."
            staged["partitioning_keys_override"] = keys
            label_bits.append(f"keys={keys}")
        elif mode_changed:
            return "Switching to numerical needs exactly one integer partitioning key."
        if request.partition_size is None:
            return "partition_size is required."
        if request.partition_size < 1:
            return "partition_size must be at least 1."
        if trigger_reason == "user":
            min_size = _min_user_partition_size(schema)
            if request.partition_size < min_size:
                return f"partition_size must be at least {min_size:,} for this table."
        staged["partition_size_override"] = request.partition_size
        label_bits.append(f"partition_size={request.partition_size}")
    elif new_mode == "md5":
        if request.partition_count is None:
            return "partition_count is required."
        if request.partition_count < 1:
            return "partition_count must be at least 1."
        if trigger_reason == "user" and request.partition_count > MAX_USER_PARTITION_COUNT:
            return f"partition_count must be at most {MAX_USER_PARTITION_COUNT}."
        if keys:
            staged["partitioning_keys_override"] = keys
            label_bits.append(f"keys={keys}")
        elif mode_changed:
            # Switching INTO md5: clear any stale keys override so md5 falls back to the table's primary keys
            # instead of a date column pinned by an earlier datetime attempt.
            staged["partitioning_keys_override"] = None
        staged["partition_count_override"] = request.partition_count
        label_bits.append(f"partition_count={request.partition_count}")
    else:
        # Exhaustive over PartitionMode, so mypy asks for an update here if a new mode is ever added.
        assert_never(new_mode)

    return StagedRepartition(
        label=", ".join(label_bits) if label_bits else "repartition",
        # The next run's pre-extraction activity rewrites the existing S3 data into this scheme in place: no
        # source re-pull, no reset.
        target={
            "partition_mode": new_mode,
            "partition_format": staged.get("partition_format"),
            "partition_count": staged.get("partition_count_override"),
            "partition_size": staged.get("partition_size_override"),
            "partition_keys": (
                staged.get("partitioning_keys_override") or schema.partitioning_keys or schema.primary_key_columns or []
            ),
            "trigger_reason": trigger_reason,
            "attempts": 0,
        },
    )


def _min_user_partition_size(schema: ExternalDataSchema) -> int:
    # Keeps a dense integer key to about MAX_USER_PARTITION_COUNT buckets.
    table = schema.table
    row_count = table.row_count if table is not None else None
    return max(1, math.ceil((row_count or 0) / MAX_USER_PARTITION_COUNT))


def _unknown_columns(schema: ExternalDataSchema, keys: list[str]) -> list[str]:
    # A missing key reads as null for every row, which puts the whole table in one partition.
    table = schema.table
    columns = (table.columns or {}) if table is not None else {}
    if not columns:
        return []
    known = {str(name).lower() for name in columns}
    return [key for key in keys if key.lower() not in known]


def measure_live_partition_bytes(schema: ExternalDataSchema) -> dict[str | None, int] | None:
    """Bytes per partition of the table on disk, from the Delta log. None when there is no table yet."""
    uri = build_delta_table_uri(schema.folder_path(), schema.resolved_s3_folder_name or schema.name)
    storage_options = delta_storage_options()
    if not deltalake.DeltaTable.is_deltatable(uri, storage_options=storage_options):
        return None
    return measure_partition_bytes(deltalake.DeltaTable(uri, storage_options=storage_options))


def _live_partition_bytes_cache_key(schema: ExternalDataSchema) -> str:
    latest_job_id = (
        ExternalDataJob.objects.filter(
            team_id=schema.team_id, schema_id=schema.id, status=ExternalDataJob.Status.COMPLETED
        )
        .order_by("-created_at")
        .values_list("id", flat=True)
        .first()
    )
    return f"warehouse_repartition_partition_bytes:v1:{schema.id}:{latest_job_id}:{schema.last_repartition_at}"


def cached_live_partition_bytes(schema: ExternalDataSchema) -> dict[str | None, int] | None:
    """`measure_live_partition_bytes`, reused for a few minutes while no new data reaches the table.

    The Delta log read runs in the web request, so a repeated request must not read it again. A read that
    raises is not cached.
    """
    key = _live_partition_bytes_cache_key(schema)
    try:
        cached = cache.get(key)
    except Exception:
        logger.warning("repartition_partition_bytes_cache_read_failed", schema_id=str(schema.id), exc_info=True)
        cached = None
    if cached is not None:
        return cached["partition_bytes"]
    partition_bytes = measure_live_partition_bytes(schema)
    try:
        # Wrapped, so a table with no Delta log yet (None) is cached too.
        cache.set(key, {"partition_bytes": partition_bytes}, LIVE_PARTITION_BYTES_CACHE_SECONDS)
    except Exception:
        logger.warning("repartition_partition_bytes_cache_write_failed", schema_id=str(schema.id), exc_info=True)
    return partition_bytes


def estimate_largest_partition_bytes(
    schema: ExternalDataSchema, partition_bytes: dict[str | None, int], target: dict[str, Any]
) -> int | None:
    """An estimate of the largest partition after rewriting into `target`, or None when unknown.

    An upper bound where the new partitions are unions of the old ones (a coarser datetime tier, an md5 count
    that divides the current one, a numerical size that is a multiple of the current one), and where a finer
    layout of the same scheme cannot grow a partition (every finer tier except month to week). The other md5
    branches are averages, not bounds: a new md5 layout over the primary key assumes an even spread, and a new
    md5 count that does not divide the current one assumes the current skew. Keys can hash unevenly, so a
    customer's rewrite measures its result and refuses the swap when a partition is over the budget (see
    `repartition_table_in_place`). Any other change depends on values the Delta log does not record.
    """
    if not partition_bytes:
        return 0
    total = sum(partition_bytes.values())
    current_max = max(partition_bytes.values())
    mode = target["partition_mode"]
    keys = list(target.get("partition_keys") or [])
    same_keys = keys == list(schema.partitioning_keys or schema.primary_key_columns or [])

    if mode == "md5" and keys and keys == list(schema.primary_key_columns or []):
        if (
            schema.partition_mode == "md5"
            and schema.partition_count
            and schema.partition_count % target["partition_count"] == 0
        ):
            simulated = simulate_modulo_coarsening(partition_bytes, target["partition_count"])
            if simulated:
                return max(simulated.values())
        return math.ceil(total / target["partition_count"])

    if mode != schema.partition_mode or not same_keys:
        return None

    if mode == "datetime":
        current_format: PartitionFormat = schema.partition_format or "month"
        new_format: PartitionFormat = target["partition_format"]
        if DATETIME_FORMAT_TIERS.index(new_format) >= DATETIME_FORMAT_TIERS.index(current_format):
            # An ISO week can straddle two months, so a weekly partition can take rows from two monthly ones.
            return 2 * current_max if (current_format, new_format) == ("month", "week") else current_max
        simulated = simulate_datetime_coarsening(partition_bytes, current_format, new_format)
        return max(simulated.values()) if simulated else None

    if mode == "md5":
        current_count = schema.partition_count
        new_count = target["partition_count"]
        if not current_count:
            return None
        if current_count % new_count == 0:
            simulated = simulate_modulo_coarsening(partition_bytes, new_count)
            return max(simulated.values()) if simulated else None
        # Rows move between buckets, but the hash keeps the current skew between buckets.
        return math.ceil(current_max * current_count / new_count)

    if mode == "numerical":
        current_size = schema.partition_size
        new_size = target["partition_size"]
        if not current_size:
            return None
        if new_size <= current_size and current_size % new_size == 0:
            return current_max
        if new_size < current_size:
            # A new bucket can straddle two old ones.
            return 2 * current_max
        if new_size % current_size == 0:
            simulated = simulate_numerical_coarsening(partition_bytes, new_size // current_size)
            return max(simulated.values()) if simulated else None
        return None

    return None


def _budget_refusal(
    schema: ExternalDataSchema, target: dict[str, Any], *, refuse_unknown: bool
) -> tuple[RepartitionRefusal, str] | None:
    """Why the target must not be staged because of its partition sizes, or None when it fits.

    A partition over the budget is what makes a merge run out of memory. A customer's rewrite also checks
    its result before the swap, but a refusal here costs no rewrite.
    """
    try:
        partition_bytes = cached_live_partition_bytes(schema)
    except Exception as e:
        return RepartitionRefusal.READ_FAILED, f"Could not read the table's current partitions: {type(e).__name__}."
    if not partition_bytes:
        # Nothing on disk yet, so the first sync writes the new layout and nothing is rewritten.
        return None
    budget = split_budget_bytes(schema)
    if sum(partition_bytes.values()) <= budget:
        return None
    estimate = estimate_largest_partition_bytes(schema, partition_bytes, target)
    if estimate is None:
        if refuse_unknown:
            return (
                RepartitionRefusal.UNKNOWN_SIZE,
                "PostHog can't predict partition sizes for this change. Keep the current mode and keys, "
                "or choose a scheme whose partitions are unions of the current ones.",
            )
        return None
    if estimate > budget:
        return (
            RepartitionRefusal.OVER_BUDGET,
            f"The largest partition would hold about {estimate:,} bytes, over the {budget:,} byte limit. "
            "Choose a finer scheme.",
        )
    return None


def _limits_refusal(schema: ExternalDataSchema) -> tuple[RepartitionRefusal, str] | None:
    if schema.is_cdc:
        return RepartitionRefusal.UNSUPPORTED, "Tables synced with change data capture can't be repartitioned."
    if not schema.should_sync:
        return RepartitionRefusal.UNSUPPORTED, "Turn on syncing for this table first."
    # A run started while another sync holds the table's lock exits without a job, so nothing would resume the
    # schedule this request pauses.
    if ExternalDataJob.objects.filter(
        team_id=schema.team_id, schema_id=schema.id, status=ExternalDataJob.Status.RUNNING
    ).exists():
        return RepartitionRefusal.BUSY, "A sync is running for this table. Try again when it finishes."
    return _config_refusal(schema.sync_type_config or {})


def _config_refusal(config: dict[str, Any]) -> tuple[RepartitionRefusal, str] | None:
    if _is_busy(config):
        return RepartitionRefusal.BUSY, "A repartition is already queued or running for this table."
    remaining = cooldown_seconds_remaining(ExternalDataSchema(sync_type_config=config))
    if remaining > 0:
        hours = math.ceil(remaining / 3600)
        return (
            RepartitionRefusal.COOLDOWN,
            f"This table was repartitioned recently. Try again in about {hours} hour{'s' if hours != 1 else ''}.",
        )
    return None


def _is_busy(config: dict[str, Any]) -> bool:
    return any(
        config.get(key) is not None for key in ("repartition_pending", "repartition_swap", "delta_revive_required")
    )


def stage_repartition(
    schema: ExternalDataSchema,
    request: RepartitionRequest,
    *,
    trigger_reason: RepartitionTrigger,
    requested_by_id: int | None = None,
) -> RepartitionOutcome:
    """Validate a chosen scheme, stage it as `repartition_pending`, and start one run that rewrites the table.

    Both callers get the scheme validation and the budget check. A customer (`user`) also gets the limits: one
    repartition at a time, the cooldown after the last one, and no scheme whose size can't be predicted. A
    customer's table then moves to the `manual` policy, so the controller does not undo the chosen layout.
    """
    is_user = trigger_reason == "user"
    if is_user:
        limits = _limits_refusal(schema)
        if limits is not None:
            return RepartitionOutcome(refusal=limits[0], message=limits[1])

    staged = build_repartition_target(schema, request, trigger_reason=trigger_reason)
    if isinstance(staged, str):
        return RepartitionOutcome(refusal=RepartitionRefusal.INVALID_SCHEME, message=staged)

    budget = _budget_refusal(schema, staged.target, refuse_unknown=is_user)
    if budget is not None:
        return RepartitionOutcome(refusal=budget[0], message=budget[1])

    def record_flagged() -> None:
        props = base_event_props(schema, schema.source, None)
        props.update(
            {
                "trigger_reason": trigger_reason,
                "partition_mode_after": staged.target["partition_mode"],
                "partition_format_after": staged.target["partition_format"],
                "partition_count_after": staged.target["partition_count"],
                "partition_size_after": staged.target["partition_size"],
                "partition_keys_after": staged.target["partition_keys"],
                "max_partition_bytes_before": schema.max_partition_bytes,
            }
        )
        capture_repartition_event("warehouse_repartition_flagged", props, requested_by_id=requested_by_id)

    outcome = _pause_save_and_resync(schema, staged, is_user=is_user, on_staged=record_flagged)
    if not outcome.ok:
        return outcome

    if is_user and schema.partition_policy != PartitionPolicy.MANUAL:
        schema.partition_policy = PartitionPolicy.MANUAL
        schema.save(update_fields=["partition_policy", "updated_at"])
    return dataclasses.replace(outcome, partition_policy=schema.partition_policy)


def _pause_save_and_resync(
    schema: ExternalDataSchema, staged: StagedRepartition, *, is_user: bool, on_staged: Callable[[], None]
) -> RepartitionOutcome:
    # Pause the schedule, stage the target, and trigger a single run whose pre-extraction activity repartitions in
    # place from S3 before syncing. A staff run is non-billable. A customer's run imports new rows like any sync,
    # so it is billed like one.
    #
    # Pause first so the scheduled workflow doesn't race with this one (Temporal's "OnlyOne" overlap policy is
    # per-schedule, not across schedule + ad-hoc workflow). If the schedule was already paused by hand, skip
    # auto-unpause so this does not undo that.
    def error_detail(e: Exception) -> str:
        # Customers get the error type only: Temporal errors can name internal hosts.
        return type(e).__name__ if is_user else str(e)

    try:
        client = sync_connect()
    except Exception as e:
        logger.exception("repartition_temporal_connect_failed", schema_id=str(schema.id))
        return RepartitionOutcome(
            refusal=RepartitionRefusal.PAUSE_FAILED, message=f"Failed to connect to Temporal: {error_detail(e)}."
        )

    was_paused = is_schedule_paused(client, str(schema.id))
    paused_now = False
    if not was_paused:
        try:
            pause_external_data_schedule(str(schema.id))
            paused_now = True
        except Exception as e:
            logger.exception("repartition_schedule_pause_failed", schema_id=str(schema.id))
            return RepartitionOutcome(
                refusal=RepartitionRefusal.PAUSE_FAILED,
                message=f"Failed to pause schedule before resync: {error_detail(e)}.",
            )

    workflow_id = f"{schema.id}-admin-repartition-{int(time.time())}"
    previous_marker = (schema.sync_type_config or {}).get("admin_unpause_schedule_after_run")

    def stage(config: dict[str, Any]) -> None:
        # Under the row lock, so two requests cannot both stage a target, and a rewrite that finished since the
        # first check still starts the cooldown.
        refusal = _config_refusal(config) if is_user else None
        if refusal is not None:
            raise _Refused(*refusal)
        config["repartition_pending"] = staged.target
        # Read by `resume_schedule_after_ad_hoc_run` when the run completes.
        if paused_now or previous_marker:
            config["admin_unpause_schedule_after_run"] = workflow_id

    try:
        schema.sync_type_config = update_sync_type_config_keys(schema.id, schema.team_id, mutate=stage)
    except _Refused as refused:
        if paused_now:
            _unpause_quietly(schema)
        return RepartitionOutcome(refusal=refused.refusal, message=refused.message)

    # Before the run starts, so the worker's first transition finds this row and its requester.
    on_staged()

    # A run of a schema in a failure streak stands down before it makes a job, and nothing then resumes the
    # schedule this call paused. The lock activity also resumes it for a run that stands down anyway, so a
    # failed write here does not stop the run.
    try:
        request_manual_runs([schema.id], schema.team_id)
    except Exception:
        logger.exception("repartition_manual_run_request_failed", schema_id=str(schema.id))

    inputs = ExternalDataWorkflowInputs(
        team_id=schema.team_id,
        external_data_source_id=schema.source.id,
        external_data_schema_id=schema.id,
        billable=is_user,
        reset_pipeline=None,
    )
    try:
        start_external_data_workflow(client, workflow_id, inputs)
    except Exception as e:
        logger.exception("repartition_workflow_start_failed", schema_id=str(schema.id))
        # Best-effort rollback of the pause taken above. Without this, a failed workflow start leaves the schedule
        # paused forever (the marker is read by the workflow at completion, and there's no workflow if start
        # failed) and the marker orphaned in sync_type_config. The marker stays while the schedule is still
        # paused, so a later run can still resume it. The target stays staged for the next sync.
        if paused_now:
            if _unpause_quietly(schema):
                _restore_marker(schema, None)
        elif previous_marker:
            _restore_marker(schema, previous_marker)
        return RepartitionOutcome(
            message=f"Saved {staged.label}, but failed to trigger run: {error_detail(e)}. "
            "The next sync runs the repartition."
        )

    pause_note = (
        " Schedule paused for the duration of this run; will auto-unpause on a successful completion."
        if paused_now
        else " Schedule was already paused; leaving it paused."
    )
    run_note = "in-place repartition" if is_user else "non-billable in-place repartition (no source pull)"
    return RepartitionOutcome(
        message=f"{staged.label}. Triggered {run_note} (workflow_id={workflow_id}).{pause_note}",
        workflow_id=workflow_id,
        run_started=True,
    )


def _unpause_quietly(schema: ExternalDataSchema) -> bool:
    try:
        unpause_external_data_schedule(str(schema.id))
    except Exception:
        logger.exception("repartition_schedule_unpause_failed", schema_id=str(schema.id))
        return False
    return True


def _restore_marker(schema: ExternalDataSchema, marker: str | None) -> None:
    try:
        if marker is None:
            schema.sync_type_config = update_sync_type_config_keys(
                schema.id, schema.team_id, removes=["admin_unpause_schedule_after_run"]
            )
        else:
            schema.sync_type_config = update_sync_type_config_keys(
                schema.id, schema.team_id, updates={"admin_unpause_schedule_after_run": marker}
            )
    except Exception:
        pass


# Reading the history.


@frozen
class SyncJobTiming:
    job_id: str
    created_at: datetime
    duration_seconds: float
    rows_synced: int | None


@frozen
class SyncStatsWindow:
    """Sync stats for the jobs between two completed repartitions. `start` is None before the first one."""

    start: datetime | None
    end: datetime | None
    repartition_id: str | None
    job_count: int
    median_duration_seconds: float | None
    p90_duration_seconds: float | None
    median_rows_per_second: float | None


def _percentile(sorted_values: Sequence[float], fraction: float) -> float | None:
    if not sorted_values:
        return None
    # Nearest rank, so the result is always a duration a job really took.
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


def _window_stats(
    jobs: Sequence[SyncJobTiming], start: datetime | None, end: datetime | None, repartition_id: str | None
) -> SyncStatsWindow:
    in_window = [
        job for job in jobs if (start is None or job.created_at >= start) and (end is None or job.created_at < end)
    ]
    durations = sorted(job.duration_seconds for job in in_window)
    rates = [
        job.rows_synced / job.duration_seconds for job in in_window if job.rows_synced and job.duration_seconds > 0
    ]
    return SyncStatsWindow(
        start=start,
        end=end,
        repartition_id=repartition_id,
        job_count=len(in_window),
        median_duration_seconds=statistics.median(durations) if durations else None,
        p90_duration_seconds=_percentile(durations, 0.9),
        median_rows_per_second=statistics.median(rates) if rates else None,
    )


def sync_stats_windows(
    repartitions: Sequence[ExternalDataSchemaRepartition], jobs: Sequence[SyncJobTiming]
) -> list[SyncStatsWindow]:
    """Sync stats for each stretch of time between completed repartitions, oldest first.

    `jobs` must already leave out the jobs that ran a rewrite, because their duration includes it.
    """
    boundaries = sorted(
        (row for row in repartitions if row.status == RepartitionStatus.COMPLETED and row.finished_at is not None),
        key=lambda row: cast(datetime, row.finished_at),
    )
    windows: list[SyncStatsWindow] = []
    start: datetime | None = None
    opened_by: str | None = None
    for row in boundaries:
        windows.append(_window_stats(jobs, start, row.finished_at, opened_by))
        start = row.finished_at
        opened_by = str(row.id)
    windows.append(_window_stats(jobs, start, None, opened_by))
    return windows


def _rewrite_job_ids(schema: ExternalDataSchema) -> set[str]:
    # A row that reached `running`, or that a rewrite run reported (it carries the run's trigger), belongs to a
    # job whose duration includes the rewrite. The `manual` over-budget note has no trigger and ran no rewrite.
    return {
        job_id
        for job_id in ExternalDataSchemaRepartition.objects.for_team(schema.team_id)
        .filter(schema_id=schema.id, job_id__isnull=False)
        .filter(
            Q(status__in=[RepartitionStatus.RUNNING, RepartitionStatus.COMPLETED, RepartitionStatus.FAILED])
            | Q(status=RepartitionStatus.SKIPPED, trigger_reason__isnull=False)
        )
        .values_list("job_id", flat=True)
        if job_id
    }


def sync_job_timings(schema: ExternalDataSchema) -> list[SyncJobTiming]:
    excluded = _rewrite_job_ids(schema)
    rows = (
        ExternalDataJob.objects.filter(
            team_id=schema.team_id,
            schema_id=schema.id,
            status=ExternalDataJob.Status.COMPLETED,
            finished_at__isnull=False,
        )
        .order_by("-created_at")
        .values_list("id", "created_at", "finished_at", "rows_synced")[:SYNC_STATS_JOB_LIMIT]
    )
    return [
        SyncJobTiming(
            job_id=str(job_id),
            created_at=created_at,
            duration_seconds=max(0.0, (finished_at - created_at).total_seconds()),
            rows_synced=rows_synced,
        )
        for job_id, created_at, finished_at, rows_synced in rows
        if finished_at is not None and str(job_id) not in excluded
    ]


@frozen
class HistoryScheme:
    """A partition layout as a history row shows it."""

    mode: str | None
    format: str | None
    count: int | None
    size: int | None
    keys: tuple[str, ...] | None


@frozen
class RepartitionHistoryEntry:
    """One history row, as the API shows it."""

    id: str
    status: str
    trigger_reason: str | None
    # Set only for `user` repartitions. Admin rows record a PostHog staff user, who is not shown to the customer.
    requested_by_id: int | None
    job_id: str | None
    scheme_before: HistoryScheme | None
    scheme_after: HistoryScheme | None
    max_partition_bytes_before: int | None
    rows_rewritten: int | None
    duration_seconds: float | None
    error_type: str | None
    created_at: datetime
    finished_at: datetime | None


def _scheme(stored: dict[str, Any] | None) -> HistoryScheme | None:
    if not stored:
        return None
    keys = stored.get("keys")
    return HistoryScheme(
        mode=stored.get("mode"),
        format=stored.get("format"),
        count=stored.get("count"),
        size=stored.get("size"),
        keys=tuple(keys) if keys is not None else None,
    )


def _history_entry(row: ExternalDataSchemaRepartition) -> RepartitionHistoryEntry:
    return RepartitionHistoryEntry(
        id=str(row.id),
        status=row.status,
        trigger_reason=row.trigger_reason,
        requested_by_id=row.requested_by_id if row.trigger_reason == "user" else None,
        job_id=row.job_id,
        scheme_before=_scheme(row.scheme_before),
        scheme_after=_scheme(row.scheme_after),
        max_partition_bytes_before=row.max_partition_bytes_before,
        rows_rewritten=row.rows_rewritten,
        duration_seconds=row.duration_seconds,
        error_type=row.error_type,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


@frozen
class PartitioningHistory:
    repartitions: list[RepartitionHistoryEntry]
    sync_windows: list[SyncStatsWindow]


def partitioning_history(schema: ExternalDataSchema) -> PartitioningHistory:
    repartitions = list(
        ExternalDataSchemaRepartition.objects.for_team(schema.team_id)
        .filter(schema_id=schema.id)
        .order_by("-created_at")[:HISTORY_LIMIT]
    )
    return PartitioningHistory(
        repartitions=[_history_entry(row) for row in repartitions],
        sync_windows=sync_stats_windows(repartitions, sync_job_timings(schema)),
    )
