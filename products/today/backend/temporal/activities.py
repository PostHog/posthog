"""Temporal activities. Each one only calls logic. Payloads carry ids and small results only."""

from functools import partial

import temporalio.activity

from posthog.sync import database_sync_to_async

from ..logic import highlights, pinned
from ..logic.wrapped import lifecycle, narration, products, stats, voiceover
from .inputs import (
    ComputeWrappedInputs,
    FinalizeHighlightsInputs,
    HighlightSourceInputs,
    HighlightSourceResult,
    ResolvePinsInputs,
    ResolvePinsResult,
    WrappedStatsInputs,
)


@temporalio.activity.defn
async def run_highlight_source_activity(inputs: HighlightSourceInputs) -> HighlightSourceResult:
    return await database_sync_to_async(highlights.run_source, thread_sensitive=False)(inputs)


@temporalio.activity.defn
async def resolve_pins_activity(inputs: ResolvePinsInputs) -> ResolvePinsResult:
    resolve = partial(pinned.resolve_pins, publish=partial(highlights.publish_pinned, inputs))
    return await database_sync_to_async(resolve, thread_sensitive=False)(inputs)


@temporalio.activity.defn
async def finalize_highlights_activity(inputs: FinalizeHighlightsInputs) -> None:
    await database_sync_to_async(highlights.finalize, thread_sensitive=False)(inputs)


@temporalio.activity.defn
async def detect_wrapped_products_activity(inputs: ComputeWrappedInputs) -> list[str]:
    return await database_sync_to_async(products.products_in_use_by, thread_sensitive=False)(inputs.team_id)


@temporalio.activity.defn
async def fetch_wrapped_stats_activity(inputs: WrappedStatsInputs) -> None:
    fetch = partial(stats.fetch_stats, inputs.team_id, inputs.wrapped_id, inputs.products)
    await database_sync_to_async(fetch, thread_sensitive=False)()


@temporalio.activity.defn
async def write_wrapped_narration_activity(inputs: ComputeWrappedInputs) -> None:
    write = partial(narration.write_narration, inputs.team_id, inputs.wrapped_id)
    await database_sync_to_async(write, thread_sensitive=False)()


@temporalio.activity.defn
async def voice_wrapped_narration_activity(inputs: ComputeWrappedInputs) -> None:
    voice = partial(voiceover.voice_narration, inputs.team_id, inputs.wrapped_id)
    await database_sync_to_async(voice, thread_sensitive=False)()


@temporalio.activity.defn
async def finalize_wrapped_activity(inputs: ComputeWrappedInputs) -> None:
    finalize = partial(lifecycle.finalize, inputs.team_id, inputs.wrapped_id)
    await database_sync_to_async(finalize, thread_sensitive=False)()


@temporalio.activity.defn
async def fail_wrapped_activity(inputs: ComputeWrappedInputs) -> None:
    fail = partial(lifecycle.mark_failed, inputs.team_id, inputs.wrapped_id)
    await database_sync_to_async(fail, thread_sensitive=False)()
