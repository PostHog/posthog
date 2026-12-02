import json
from dataclasses import asdict
from datetime import datetime, timedelta

from asgiref.sync import sync_to_async
from temporalio import activity, workflow

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.models.integration.github_readiness import GitHubAccessUnavailable, GitHubReadinessStatus
from posthog.storage import object_storage
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.scoped import scoped_temporal
from posthog.temporal.common.utils import close_db_connections

from products.signals.backend.daily_limit import daily_report_limit_gate
from products.signals.backend.github_disconnect import clear_disconnect_after_reconnect
from products.signals.backend.github_optional import ResearchAccessPolicy
from products.signals.backend.github_readiness import enabled_signal_indexes
from products.signals.backend.github_recovery import SIGNAL_BACKLOG_WINDOW
from products.signals.backend.quota import self_driving_quota_gate
from products.signals.backend.temporal import metrics
from products.signals.backend.temporal.grouping import _complete_signal_batch
from products.signals.backend.temporal.grouping_v2 import read_signals_from_s3_activity
from products.signals.backend.temporal.types import (
    EmitSignalInputs,
    FlushBufferInput,
    ReadSignalsFromS3Input,
    SignalBacklogState,
)
from products.tasks.backend.facade.github_readiness import get_team_github_readiness

MAX_HELD_SIGNALS = 500
REPLAY_BATCH_SIZE = 20
REPLAY_INTERVAL = timedelta(minutes=1)


def _can_group_signals(team_id: int) -> bool:
    try:
        if not clear_disconnect_after_reconnect(team_id):
            return False
    except GitHubAccessUnavailable:
        return False
    status = get_team_github_readiness(team_id).status
    if status == GitHubReadinessStatus.READY or ResearchAccessPolicy.enabled(team_id):
        return True
    if status == GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE:
        return get_team_github_readiness(team_id, verify=True).status == GitHubReadinessStatus.READY
    return False


@activity.defn
@scoped_temporal()
@close_db_connections
async def check_signal_backlog_activity(team_id: int) -> bool:
    return await database_sync_to_async_pool(_can_group_signals)(team_id)


@activity.defn
@scoped_temporal()
@close_db_connections
async def can_replay_signal_backlog_activity(team_id: int) -> bool:
    def check() -> bool:
        team = Team.objects.select_related("organization").get(pk=team_id)
        return not self_driving_quota_gate(team).enforced and not daily_report_limit_gate(team).limited

    return await database_sync_to_async_pool(check)()


@activity.defn
@scoped_temporal()
@close_db_connections
async def enabled_backlog_signals_activity(input: FlushBufferInput) -> list[int]:
    if not await Team.objects.filter(pk=input.team_id, organization__is_ai_data_processing_approved=True).aexists():
        return []
    return await database_sync_to_async_pool(enabled_signal_indexes)(input.team_id, input.signals)


def _backlog_deadline(signal: EmitSignalInputs) -> datetime:
    if signal.buffered_at is None:
        raise ValueError("A buffered signal must have an arrival time")
    observed = datetime.fromisoformat(signal.observed_at or signal.buffered_at)
    return min(observed, datetime.fromisoformat(signal.buffered_at)) + SIGNAL_BACKLOG_WINDOW


@frozen
class StoreBacklogBatch:
    object_key: str
    signals: list[EmitSignalInputs]


@activity.defn
@scoped_temporal()
async def store_signal_backlog_activity(batch: StoreBacklogBatch) -> None:
    await sync_to_async(object_storage.write, thread_sensitive=False)(
        batch.object_key, json.dumps([asdict(s) for s in batch.signals])
    )


@activity.defn
@scoped_temporal()
async def delete_signal_backlog_activity(object_key: str) -> None:
    await sync_to_async(object_storage.delete, thread_sensitive=False)(object_key)


async def _release_page(team_id: int, signals: list[EmitSignalInputs], ready: bool) -> list[EmitSignalInputs]:
    eligible: set[int] = set()
    if ready:
        eligible.update(
            await workflow.execute_activity(
                enabled_backlog_signals_activity,
                FlushBufferInput(team_id, signals),
                start_to_close_timeout=timedelta(minutes=1),
            )
        )
    now = workflow.now()
    expired = {i for i, signal in enumerate(signals) if _backlog_deadline(signal) <= now}
    if expired:
        metrics.increment_dropped(stage="buffer", reason="expired", count=len(expired))
    eligible -= expired
    if len(eligible) != len(signals):
        await _complete_signal_batch([s for i, s in enumerate(signals) if i not in eligible], {})
    return [s for i, s in enumerate(signals) if i in eligible]


class SignalBacklog:
    """One buffer workflow owns the environment's FIFO."""

    def __init__(self, state: SignalBacklogState | None) -> None:
        self.state = state

    def next_wakeup(self) -> timedelta | None:
        if self.state is None:
            return None
        wake_at = min(self.state.check_at, self.state.head_expires_at or workflow.now())
        return max(timedelta(0), wake_at - workflow.now())

    async def _head(self, state: SignalBacklogState) -> list[EmitSignalInputs]:
        page = await workflow.execute_activity(
            read_signals_from_s3_activity,
            ReadSignalsFromS3Input(f"{state.prefix}/{state.head}"),
            start_to_close_timeout=timedelta(minutes=1),
        )
        return page.signals[state.head_offset :]

    async def _consume(self, state: SignalBacklogState, page: list[EmitSignalInputs], count: int) -> None:
        state.retained -= count
        if count < len(page):
            state.head_offset += count
            state.head_expires_at = max(_backlog_deadline(s) for s in page[count:])
            return
        await workflow.execute_activity(
            delete_signal_backlog_activity, f"{state.prefix}/{state.head}", start_to_close_timeout=timedelta(minutes=1)
        )
        state.head += 1
        state.head_offset = 0
        state.head_expires_at = None

    async def _hold(self, state: SignalBacklogState, incoming: list[EmitSignalInputs]) -> None:
        now = workflow.now()
        expired = [s for s in incoming if _backlog_deadline(s) <= now]
        if expired:
            await _complete_signal_batch(expired, {})
            metrics.increment_dropped(stage="buffer", reason="expired", count=len(expired))
            incoming = [s for s in incoming if _backlog_deadline(s) > now]
        if not incoming:
            return
        if len(incoming) > MAX_HELD_SIGNALS:
            await _complete_signal_batch(incoming[:-MAX_HELD_SIGNALS], {})
            metrics.increment_dropped(stage="buffer", reason="backlog_capacity", count=len(incoming) - MAX_HELD_SIGNALS)
            incoming = incoming[-MAX_HELD_SIGNALS:]
        while state.retained + len(incoming) > MAX_HELD_SIGNALS:
            page = await self._head(state)
            excess = min(len(page), state.retained + len(incoming) - MAX_HELD_SIGNALS)
            await _complete_signal_batch(page[:excess], {})
            metrics.increment_dropped(stage="buffer", reason="backlog_capacity", count=excess)
            await self._consume(state, page, excess)
        await workflow.execute_activity(
            store_signal_backlog_activity,
            StoreBacklogBatch(object_key=f"{state.prefix}/{state.tail}", signals=incoming),
            start_to_close_timeout=timedelta(minutes=2),
        )
        if state.tail == state.head:
            state.head_expires_at = max(_backlog_deadline(s) for s in incoming)
        state.tail += 1
        state.retained += len(incoming)

    async def admit(self, team_id: int, incoming: list[EmitSignalInputs]) -> list[EmitSignalInputs]:
        state = self.state
        ready = False
        now = workflow.now()
        if state is None or now >= state.check_at or state.replay_at is not None:
            ready = await workflow.execute_activity(
                check_signal_backlog_activity, team_id, start_to_close_timeout=timedelta(minutes=1)
            )
            if ready and state is None:
                return incoming
            if state is None:
                state = self.state = SignalBacklogState(
                    prefix=f"signals/signal_batches/held/{team_id}/{workflow.info().run_id}", check_at=now
                )
        if not ready:
            if now >= state.check_at or state.replay_at is not None:
                state.check_at = now + timedelta(minutes=15)
            state.replay_at = None
            await self._hold(state, incoming)
            incoming = []
        can_replay = False
        if ready and (state.replay_at is None or now >= state.replay_at):
            can_replay = await workflow.execute_activity(
                can_replay_signal_backlog_activity, team_id, start_to_close_timeout=timedelta(minutes=1)
            )
            state.replay_at = state.check_at = now + REPLAY_INTERVAL
        if state.head != state.tail and (can_replay or state.head_expires_at is None or state.head_expires_at <= now):
            page = await self._head(state)
            state.head_expires_at = max(_backlog_deadline(s) for s in page)
            if can_replay or state.head_expires_at <= now:
                count = min(REPLAY_BATCH_SIZE, len(page)) if can_replay else len(page)
                released = await _release_page(team_id, page[:count], can_replay)
                await self._consume(state, page, count)
                incoming = released + incoming
        if state.head == state.tail:
            self.state = None
        return incoming
