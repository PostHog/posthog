import random
import asyncio
from uuid import UUID

import structlog
from temporalio import activity

from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.search_attributes import POSTHOG_SCHEDULE_FINGERPRINT_KEY

from products.replay_vision.backend.temporal.constants import (
    LIST_ENABLED_SCANNERS_TIMEOUT,
    RECONCILE_MAX_SCHEDULE_DELETES_PER_TICK,
    RECONCILE_MAX_SCHEDULE_UPSERTS_PER_TICK,
    SCANNER_SCHEDULE_ID_PREFIX,
    SCANNER_SCHEDULE_TYPE,
    SWEEP_SCANNER_WORKFLOW_NAME,
)
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.query_budget import bounded_queries
from products.replay_vision.backend.temporal.reconciler_types import (
    DeleteScannerScheduleActivityInputs,
    EnabledScannerEntry,
    ScannerScheduleEntry,
    ScannerScheduleOpsPlan,
    UpsertScannerScheduleActivityInputs,
)
from products.replay_vision.backend.temporal.schedule import (
    ScannerScheduleState,
    a_delete_scanner_schedule,
    a_upsert_scanner_schedule,
    load_enabled_scanner_schedule_states,
)

logger = structlog.get_logger(__name__)


def _load_enabled_scanner_schedule_states() -> dict[UUID, ScannerScheduleState]:
    with bounded_queries(LIST_ENABLED_SCANNERS_TIMEOUT):
        return load_enabled_scanner_schedule_states()


async def _list_enabled_scanners() -> list[EnabledScannerEntry]:
    """Every enabled, unpaused ReplayScanner with its current fingerprint."""
    states = await database_sync_to_async(_load_enabled_scanner_schedule_states)()
    return [
        EnabledScannerEntry(scanner_id=sid, team_id=state.team_id, fingerprint=state.fingerprint)
        for sid, state in states.items()
    ]


def _schedule_fingerprint(listing: object) -> str | None:
    # Distinguish missing attribute (Temporal shape change) from unstamped (legacy schedule).
    try:
        attrs = listing.typed_search_attributes  # type: ignore[attr-defined]
    except AttributeError:
        logger.warning(
            "replay_vision.reconciler.listing_missing_search_attributes",
            schedule_id=getattr(listing, "id", "<unknown>"),
        )
        return None
    for pair in attrs:
        if pair.key.name == POSTHOG_SCHEDULE_FINGERPRINT_KEY.name:
            return pair.value
    return None


async def _list_scanner_schedules() -> list[ScannerScheduleEntry]:
    """Existing per-scanner schedules in Temporal; fingerprint is None for legacy schedules."""
    client = await async_connect()
    prefix = f"{SCANNER_SCHEDULE_ID_PREFIX}-"
    entries: list[ScannerScheduleEntry] = []
    async for listing in await client.list_schedules(query=f'PostHogScheduleType = "{SCANNER_SCHEDULE_TYPE}"'):
        if not listing.id.startswith(prefix):
            continue
        if getattr(getattr(listing.schedule, "action", None), "workflow", None) != SWEEP_SCANNER_WORKFLOW_NAME:
            continue
        try:
            scanner_id = UUID(listing.id[len(prefix) :])
        except ValueError:
            logger.warning("replay_vision.reconciler.unparseable_schedule_id", schedule_id=listing.id)
            continue
        entries.append(ScannerScheduleEntry(scanner_id=scanner_id, fingerprint=_schedule_fingerprint(listing)))
    return entries


def plan_scanner_schedule_ops(
    enabled_entries: list[EnabledScannerEntry],
    existing: list[ScannerScheduleEntry],
    rng: random.Random | None = None,
) -> ScannerScheduleOpsPlan:
    enabled = {entry.scanner_id: entry for entry in enabled_entries}
    # Legacy untagged schedules surface as None and naturally drift on first tick.
    existing_fingerprints = {entry.scanner_id: entry.fingerprint for entry in existing}
    drifted = {
        sid
        for sid in enabled.keys() & existing_fingerprints.keys()
        if existing_fingerprints[sid] != enabled[sid].fingerprint
    }
    rng = rng or random.Random()

    def shuffled(ids: set[UUID]) -> list[UUID]:
        # Shuffled, so scanners whose operation fails on every tick can't keep the rest of their group behind them.
        return rng.sample(sorted(ids), len(ids))

    # Missing schedules first, because a scanner without one does not sweep at all.
    to_upsert = [*shuffled(enabled.keys() - existing_fingerprints.keys()), *shuffled(drifted)]
    to_delete = shuffled(existing_fingerprints.keys() - enabled.keys())
    return ScannerScheduleOpsPlan(
        upserts=[
            UpsertScannerScheduleActivityInputs(scanner_id=sid, team_id=enabled[sid].team_id)
            for sid in to_upsert[:RECONCILE_MAX_SCHEDULE_UPSERTS_PER_TICK]
        ],
        deletes=to_delete[:RECONCILE_MAX_SCHEDULE_DELETES_PER_TICK],
    )


@activity.defn
@track_activity()
async def plan_scanner_schedule_ops_activity() -> ScannerScheduleOpsPlan:
    """Diffs the scanner table against Temporal here, so only the capped operations cross the payload limit."""
    # TaskGroup cancels the other listing when one fails, so a dead tick stops paging Temporal.
    async with asyncio.TaskGroup() as group:
        enabled = group.create_task(_list_enabled_scanners())
        existing = group.create_task(_list_scanner_schedules())
    return plan_scanner_schedule_ops(enabled.result(), existing.result())


@activity.defn
@track_activity()
async def upsert_scanner_schedule_activity(inputs: UpsertScannerScheduleActivityInputs) -> None:
    await a_upsert_scanner_schedule(inputs.scanner_id, inputs.team_id)


@activity.defn
@track_activity()
async def delete_scanner_schedule_activity(inputs: DeleteScannerScheduleActivityInputs) -> None:
    await a_delete_scanner_schedule(inputs.scanner_id)
