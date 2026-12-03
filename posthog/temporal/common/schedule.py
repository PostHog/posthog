from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from asgiref.sync import async_to_sync
from temporalio.client import (
    Client,
    Schedule,
    ScheduleDescription,
    ScheduleOverlapPolicy,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.service import RPCError, RPCStatusCode

if TYPE_CHECKING:
    from temporalio.common import TypedSearchAttributes

logger = structlog.get_logger(__name__)


@async_to_sync
async def trigger_schedule_buffer_one(temporal: Client, schedule_id: str):
    """Trigger a Temporal Schedule using BUFFER_ONE overlap policy."""
    return await a_trigger_schedule_buffer_one(temporal, schedule_id)


async def a_trigger_schedule_buffer_one(temporal: Client, schedule_id: str):
    """Async trigger a Temporal Schedule using BUFFER_ONE overlap policy."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.trigger(
        overlap=ScheduleOverlapPolicy.BUFFER_ONE,
    )


@async_to_sync
async def create_schedule(
    temporal: Client,
    id: str,
    schedule: Schedule,
    trigger_immediately: bool = False,
    search_attributes: TypedSearchAttributes | None = None,
):
    """Create a Temporal Schedule."""
    return await temporal.create_schedule(
        id=id,
        schedule=schedule,
        trigger_immediately=trigger_immediately,
        search_attributes=search_attributes,
    )


async def a_create_schedule(
    temporal: Client,
    id: str,
    schedule: Schedule,
    trigger_immediately: bool = False,
    search_attributes: TypedSearchAttributes | None = None,
):
    """Async create a Temporal Schedule."""
    return await temporal.create_schedule(
        id=id,
        schedule=schedule,
        trigger_immediately=trigger_immediately,
        search_attributes=search_attributes,
    )


def _keep_pause(schedule: Schedule, current: ScheduleDescription) -> None:
    """Carry a pause, and the note that gives its reason, onto a replacement definition.

    An update replaces the whole schedule, its state included, so a definition built unpaused would
    otherwise unpause a schedule that something paused on purpose.
    """
    if current.schedule.state.paused:
        schedule.state.paused = True
        schedule.state.note = current.schedule.state.note


@async_to_sync
async def update_schedule(
    temporal: Client,
    id: str,
    schedule: Schedule,
    keep_tz: bool = False,
    search_attributes: TypedSearchAttributes | None = None,
    keep_paused: bool = False,
) -> None:
    """Update a Temporal Schedule."""
    handle = temporal.get_schedule_handle(id)

    if keep_tz:
        desc = await handle.describe()
        schedule.spec.time_zone_name = desc.schedule.spec.time_zone_name

    async def updater(update_input: ScheduleUpdateInput) -> ScheduleUpdate:
        if keep_paused:
            _keep_pause(schedule, update_input.description)
        return ScheduleUpdate(schedule=schedule, search_attributes=search_attributes)

    return await handle.update(
        updater=updater,
    )


async def a_update_schedule(
    temporal: Client,
    id: str,
    schedule: Schedule,
    search_attributes: TypedSearchAttributes | None = None,
    keep_paused: bool = False,
) -> None:
    """Async update a Temporal Schedule."""
    handle = temporal.get_schedule_handle(id)

    async def updater(update_input: ScheduleUpdateInput) -> ScheduleUpdate:
        if keep_paused:
            _keep_pause(schedule, update_input.description)
        return ScheduleUpdate(schedule=schedule, search_attributes=search_attributes)

    return await handle.update(
        updater=updater,
    )


@async_to_sync
async def unpause_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Unpause a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.unpause(note=note)


@async_to_sync
async def delete_schedule(temporal: Client, schedule_id: str) -> None:
    """Delete a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.delete()


async def a_delete_schedule(temporal: Client, schedule_id: str) -> None:
    """Async delete a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.delete()


@async_to_sync
async def describe_schedule(temporal: Client, schedule_id: str):
    """Describe a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    return await handle.describe()


async def a_describe_schedule(temporal: Client, schedule_id: str) -> ScheduleDescription:
    """Async describe a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    return await handle.describe()


@async_to_sync
async def pause_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Pause a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.pause(note=note)


async def a_pause_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Pause a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.pause(note=note)


async def a_unpause_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Unpause a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.unpause(note=note)


class SchedulePauseNotAppliedError(Exception):
    """The schedule still reports its old paused state after the patch was sent again."""


_SET_PAUSED_ATTEMPTS = 3


async def a_set_schedule_paused(temporal: Client, schedule_id: str, paused: bool, note: str | None = None) -> None:
    """Pause or unpause a schedule, and return only after the schedule reports the new state.

    The scheduler workflow keeps one pending patch. When two patch signals arrive before it runs, it applies
    only the second one. A trigger sent right after an unpause can therefore drop the unpause, and the schedule
    stays paused although the trigger starts a run. Temporal answers a describe only after the scheduler
    applies the patches it has received, so the next patch from this caller cannot replace this one. A patch
    from another client can still arrive in the same task and replace it, so the patch is sent again when the
    describe shows the old state.

    A describe that fails does not fail the call. Temporal already accepted the patch, and a caller that
    aborted on the error could leave a schedule paused with nothing recorded to resume it.
    """
    handle = temporal.get_schedule_handle(schedule_id)
    for _ in range(_SET_PAUSED_ATTEMPTS):
        if paused:
            await handle.pause(note=note)
        else:
            await handle.unpause(note=note)
        try:
            description = await handle.describe()
        except RPCError:
            logger.warning("schedule_pause_not_confirmed", schedule_id=schedule_id, paused=paused, exc_info=True)
            return
        if description.schedule.state.paused == paused:
            return
    raise SchedulePauseNotAppliedError(f"Schedule {schedule_id} is still {'unpaused' if paused else 'paused'}")


@async_to_sync
async def set_schedule_paused(temporal: Client, schedule_id: str, paused: bool, note: str | None = None) -> None:
    await a_set_schedule_paused(temporal, schedule_id, paused, note)


@async_to_sync
async def trigger_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Trigger a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.trigger()


async def a_trigger_schedule(temporal: Client, schedule_id: str, note: str | None = None) -> None:
    """Trigger a Temporal Schedule."""
    handle = temporal.get_schedule_handle(schedule_id)
    await handle.trigger()


@async_to_sync
async def schedule_exists(temporal: Client, schedule_id: str) -> bool:
    """Check whether a schedule exists."""
    try:
        await temporal.get_schedule_handle(schedule_id).describe()
        return True
    except RPCError as e:
        if e.status == RPCStatusCode.NOT_FOUND:
            return False
        raise


async def a_schedule_exists(temporal: Client, schedule_id: str) -> bool:
    """Check whether a schedule exists. See :func:`schedule_exists`."""
    try:
        await temporal.get_schedule_handle(schedule_id).describe()
        return True
    except RPCError as e:
        if e.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
