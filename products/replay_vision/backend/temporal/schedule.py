"""Per-scanner Temporal schedule lifecycle helpers."""

import datetime as dt
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.utils import timezone

import structlog
from pydantic import BaseModel
from temporalio import common
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.common import SearchAttributePair, TypedSearchAttributes
from temporalio.service import RPCError, RPCStatusCode

from posthog.dataclasses import frozen
from posthog.scheduling.jitter import deterministic_offset
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.schedule import (
    a_create_schedule,
    a_delete_schedule,
    a_pause_schedule,
    a_schedule_exists,
    a_trigger_schedule,
    a_unpause_schedule,
    a_update_schedule,
)
from posthog.temporal.common.search_attributes import (
    POSTHOG_SCHEDULE_FINGERPRINT_KEY,
    POSTHOG_SCHEDULE_TYPE_KEY,
    POSTHOG_TEAM_ID_KEY,
)

from products.replay_vision.backend.fingerprint import SCHEDULE_FINGERPRINT_LENGTH, config_fingerprint
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.models.vision_alert import VisionAlertConfiguration
from products.replay_vision.backend.temporal.backfill_types import BackfillTickInputs
from products.replay_vision.backend.temporal.constants import (
    BACKFILL_SCANNER_WORKFLOW_NAME,
    BACKFILL_SCHEDULE_TYPE,
    BACKFILL_TICK_EXECUTION_TIMEOUT,
    BACKFILL_TICK_INTERVAL,
    SCANNER_SCHEDULE_TYPE,
    SWEEP_SCANNER_WORKFLOW_NAME,
    SWEEP_WORKFLOW_EXECUTION_TIMEOUT,
    backfill_schedule_id,
    scanner_schedule_id,
)
from products.replay_vision.backend.temporal.read_meter_types import scheduled_sweep_throttle_factor
from products.replay_vision.backend.temporal.sweep_cadence import SweepCadenceInputs, sweep_interval
from products.replay_vision.backend.temporal.sweep_types import SweepScannerInputs

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = structlog.get_logger(__name__)

# Scanner row fields whose change should retrigger the schedule via fingerprint drift.
# `enabled` is *not* in this list: `_schedule_states` only sees `enabled=True` rows, so a
# `True → False` transition is handled by the `None`-return-and-delete path, not by drift.
_FINGERPRINT_FIELDS = (
    "scanner_version",
    "sampling_rate",
    "model",
    "provider",
    "query",
    "scanner_config",
)


_CADENCE_FIELDS = (
    "created_at",
    "updated_at",
    "sweep_state__last_found_candidates_at",
    "sweep_state__sweep_paused_until",
    "sweep_state__sweep_throttle_factor",
    "sweep_throttle_factor_override",
)


@frozen
class ScannerScheduleState:
    team_id: int
    fingerprint: str
    interval: dt.timedelta


def compute_schedule_fingerprint(snapshot: dict[str, Any] | None) -> str:
    # `sort_keys=True` is recursive over dicts but not lists; assumes JSONField list ordering is stable.
    return config_fingerprint(snapshot, length=SCHEDULE_FINGERPRINT_LENGTH)


def compute_schedule_offset(entity_id: UUID, interval: dt.timedelta) -> dt.timedelta:
    """Stagger per-entity schedules across their interval so they don't all fire on the same boundary.

    Without this, sibling schedules tick together and each reads the same in-flight counts before any
    of them has persisted a row.
    """
    return deterministic_offset(str(entity_id), interval)


def _build_schedule(scanner_id: UUID, team_id: int, interval: dt.timedelta) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            SWEEP_SCANNER_WORKFLOW_NAME,
            SweepScannerInputs(scanner_id=scanner_id, team_id=team_id),
            id=f"{SWEEP_SCANNER_WORKFLOW_NAME}-{scanner_id}",
            task_queue=settings.REPLAY_VISION_TASK_QUEUE,
            execution_timeout=SWEEP_WORKFLOW_EXECUTION_TIMEOUT,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
        ),
        spec=ScheduleSpec(
            intervals=[
                ScheduleIntervalSpec(
                    every=interval,
                    offset=compute_schedule_offset(scanner_id, interval),
                )
            ]
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=interval),
    )


def _schedule_states(scanners: "QuerySet[ReplayScanner]") -> dict[UUID, ScannerScheduleState]:
    """`{scanner_id: state}` for the given enabled scanners that should have a schedule right now."""
    # Unscoped because the reconciler lists every team's scanners at once; the subquery stays pinned to each row.
    has_enabled_alert = Exists(VisionAlertConfiguration.all_teams.filter(scanner_id=OuterRef("pk"), enabled=True))
    rows = scanners.annotate(has_enabled_alert=has_enabled_alert).values(
        "id", "team_id", "has_enabled_alert", *_FINGERPRINT_FIELDS, *_CADENCE_FIELDS
    )
    now = timezone.now()
    states: dict[UUID, ScannerScheduleState] = {}
    for row in rows:
        interval = sweep_interval(
            SweepCadenceInputs(
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                last_found_candidates_at=row["sweep_state__last_found_candidates_at"],
                sweep_paused_until=row["sweep_state__sweep_paused_until"],
                # A scanner with no sweep-state row reads as unthrottled, so its own tick fails rather than every scanner's schedule.
                throttle_factor=scheduled_sweep_throttle_factor(
                    row["sweep_state__sweep_throttle_factor"] or 1, row["sweep_throttle_factor_override"]
                ),
                has_enabled_alert=row["has_enabled_alert"],
            ),
            now,
        )
        if interval is None:
            continue
        # The interval is part of the fingerprint, so a cadence change re-upserts the schedule like a config edit.
        snapshot = {k: row[k] for k in _FINGERPRINT_FIELDS} | {"sweep_interval_seconds": interval.total_seconds()}
        states[row["id"]] = ScannerScheduleState(
            team_id=row["team_id"], fingerprint=compute_schedule_fingerprint(snapshot), interval=interval
        )
    return states


def _load_schedule_state(scanner_id: UUID) -> ScannerScheduleState | None:
    """None when the scanner is missing, disabled, or paused."""
    return _schedule_states(ReplayScanner.objects.filter(pk=scanner_id, enabled=True)).get(scanner_id)


def load_enabled_scanner_schedule_states() -> dict[UUID, ScannerScheduleState]:
    """Bulk variant for the reconciler. Paused scanners are left out, so the reconciler removes their schedules."""
    return _schedule_states(ReplayScanner.objects.filter(enabled=True))


async def upsert_interval_schedule(
    client: Client,
    *,
    schedule_id: str,
    workflow_name: str,
    workflow_id: str,
    inputs: BaseModel,
    interval: dt.timedelta,
    offset: dt.timedelta,
    execution_timeout: dt.timedelta,
    search_attributes: TypedSearchAttributes | None = None,
    jitter: dt.timedelta | None = None,
) -> None:
    """Create or update a singleton interval schedule with SKIP overlap; first creation triggers immediately."""
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            workflow_name,
            inputs,
            id=workflow_id,
            task_queue=settings.REPLAY_VISION_TASK_QUEUE,
            execution_timeout=execution_timeout,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=interval, offset=offset)], jitter=jitter),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=interval),
    )
    if await a_schedule_exists(client, schedule_id):
        await a_update_schedule(client, schedule_id, schedule, search_attributes=search_attributes)
        return
    try:
        await a_create_schedule(
            client, schedule_id, schedule, trigger_immediately=True, search_attributes=search_attributes
        )
    except RPCError as e:
        if e.status != RPCStatusCode.ALREADY_EXISTS:
            raise
        # Concurrent upsert beat us to create; treat as update.
        await a_update_schedule(client, schedule_id, schedule, search_attributes=search_attributes)


async def a_upsert_scanner_schedule(scanner_id: UUID, team_id: int) -> None:
    """Reflect current scanner state in Temporal: upsert when it should sweep, delete otherwise."""
    state = await database_sync_to_async_pool(_load_schedule_state)(scanner_id)
    if state is None:
        # Row is missing, disabled or paused, so drop any stale schedule rather than leave it firing.
        logger.info("replay_vision.upsert_schedule.removing_stale", scanner_id=str(scanner_id))
        await a_delete_scanner_schedule(scanner_id)
        return

    client = await async_connect()
    schedule_id = scanner_schedule_id(scanner_id)
    schedule = _build_schedule(scanner_id, team_id, state.interval)
    search_attributes = TypedSearchAttributes(
        search_attributes=[
            SearchAttributePair(key=POSTHOG_TEAM_ID_KEY, value=team_id),
            SearchAttributePair(key=POSTHOG_SCHEDULE_TYPE_KEY, value=SCANNER_SCHEDULE_TYPE),
            SearchAttributePair(key=POSTHOG_SCHEDULE_FINGERPRINT_KEY, value=state.fingerprint),
        ]
    )

    if await a_schedule_exists(client, schedule_id):
        await a_update_schedule(client, schedule_id, schedule, search_attributes=search_attributes)
        return
    try:
        await a_create_schedule(
            client, schedule_id, schedule, trigger_immediately=True, search_attributes=search_attributes
        )
    except RPCError as e:
        if e.status != RPCStatusCode.ALREADY_EXISTS:
            raise
        # Concurrent upsert beat us to create; treat as update.
        await a_update_schedule(client, schedule_id, schedule, search_attributes=search_attributes)


async def a_upsert_backfill_schedule(
    backfill_id: UUID, team_id: int, scanner_id: UUID, client: Client | None = None
) -> None:
    """Create (or repair) the per-backfill tick schedule; first creation triggers immediately."""
    client = client or await async_connect()
    await upsert_interval_schedule(
        client,
        schedule_id=backfill_schedule_id(backfill_id),
        workflow_name=BACKFILL_SCANNER_WORKFLOW_NAME,
        workflow_id=f"{BACKFILL_SCANNER_WORKFLOW_NAME}-{backfill_id}",
        inputs=BackfillTickInputs(backfill_id=backfill_id, team_id=team_id, scanner_id=scanner_id),
        interval=BACKFILL_TICK_INTERVAL,
        execution_timeout=BACKFILL_TICK_EXECUTION_TIMEOUT,
        # Without this every backfill in the fleet ticks on the same minute boundary.
        offset=compute_schedule_offset(backfill_id, BACKFILL_TICK_INTERVAL),
        search_attributes=TypedSearchAttributes(
            search_attributes=[
                SearchAttributePair(key=POSTHOG_TEAM_ID_KEY, value=team_id),
                SearchAttributePair(key=POSTHOG_SCHEDULE_TYPE_KEY, value=BACKFILL_SCHEDULE_TYPE),
            ]
        ),
    )


async def _a_delete_schedule_idempotent(schedule_id: str, log_event: str, client: Client | None = None) -> None:
    """Delete directly and swallow the NOT_FOUND race; other RPC failures propagate."""
    client = client or await async_connect()
    try:
        await a_delete_schedule(client, schedule_id)
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise
        logger.info(log_event, schedule_id=schedule_id)


async def a_delete_backfill_schedule(backfill_id: UUID, client: Client | None = None) -> None:
    await _a_delete_schedule_idempotent(
        backfill_schedule_id(backfill_id), "replay_vision.delete_backfill_schedule.already_gone", client
    )


async def a_pause_backfill_schedule(backfill_id: UUID, note: str, client: Client | None = None) -> None:
    """Idempotent — pausing a missing schedule is a no-op."""
    client = client or await async_connect()
    try:
        await a_pause_schedule(client, backfill_schedule_id(backfill_id), note=note)
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise


async def a_resume_backfill_schedule(backfill_id: UUID, team_id: int, scanner_id: UUID) -> None:
    """Unpause the tick schedule and fire a tick right away so a resume feels immediate.

    A lost schedule is recreated instead of failing the resume (creation triggers immediately).
    """
    client = await async_connect()
    schedule_id = backfill_schedule_id(backfill_id)
    try:
        await a_unpause_schedule(client, schedule_id, note="user resume")
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise
        await a_upsert_backfill_schedule(backfill_id, team_id, scanner_id, client)
        return
    await a_trigger_schedule(client, schedule_id)


async def a_delete_scanner_schedule(scanner_id: UUID) -> None:
    await _a_delete_schedule_idempotent(scanner_schedule_id(scanner_id), "replay_vision.delete_schedule.already_gone")
