"""Temporal workflows: compute highlights, and compute a project's Wrapped."""

import asyncio
from datetime import timedelta

import temporalio.common
import temporalio.workflow
from temporalio.exceptions import ActivityError

from posthog.temporal.common.base import PostHogWorkflow

with temporalio.workflow.unsafe.imports_passed_through():
    from .activities import (
        detect_wrapped_products_activity,
        fail_wrapped_activity,
        fetch_wrapped_stats_activity,
        finalize_highlights_activity,
        finalize_wrapped_activity,
        resolve_pins_activity,
        run_highlight_source_activity,
        voice_wrapped_narration_activity,
        write_wrapped_narration_activity,
    )
    from .inputs import (
        HIGHLIGHTS_WORKFLOW_NAME,
        WRAPPED_WORKFLOW_NAME,
        ComputeHighlightsInputs,
        ComputeWrappedInputs,
        FinalizeHighlightsInputs,
        HighlightSourceInputs,
        HighlightSourceResult,
        ResolvePinsInputs,
        ResolvePinsResult,
        WrappedStatsInputs,
    )

HIGHLIGHT_SOURCE_TIMEOUT = timedelta(seconds=180)
HIGHLIGHT_SOURCE_TOTAL_TIMEOUT = timedelta(seconds=240)
FINALIZE_HIGHLIGHTS_TIMEOUT = timedelta(seconds=30)


@temporalio.workflow.defn(name=HIGHLIGHTS_WORKFLOW_NAME)
class ComputeTodayHighlightsWorkflow(PostHogWorkflow):
    inputs_cls = ComputeHighlightsInputs

    @temporalio.workflow.run
    async def run(self, inputs: ComputeHighlightsInputs) -> None:
        sources = asyncio.gather(*(_run_source(inputs, name) for name in inputs.source_names))
        if inputs.pins:
            results, pinned = await asyncio.gather(sources, _resolve_pins(inputs))
        else:
            results, pinned = await sources, ResolvePinsResult(found="[]")
        await temporalio.workflow.execute_activity(
            finalize_highlights_activity,
            FinalizeHighlightsInputs(
                team_id=inputs.team_id,
                highlights_id=inputs.highlights_id,
                results=list(results),
                pins=inputs.pins,
                pinned=pinned.found,
                pins_failed=pinned.failed,
            ),
            start_to_close_timeout=FINALIZE_HIGHLIGHTS_TIMEOUT,
            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
        )


async def _run_source(inputs: ComputeHighlightsInputs, source_name: str) -> HighlightSourceResult:
    try:
        return await temporalio.workflow.execute_activity(
            run_highlight_source_activity,
            HighlightSourceInputs(
                team_id=inputs.team_id,
                user_id=inputs.user_id,
                local_day=inputs.local_day,
                scopes=inputs.scopes,
                source_name=source_name,
                pinned=[pin.key for pin in inputs.pins],
                hidden=inputs.hidden,
                highlights_id=inputs.highlights_id,
            ),
            start_to_close_timeout=HIGHLIGHT_SOURCE_TIMEOUT,
            schedule_to_close_timeout=HIGHLIGHT_SOURCE_TOTAL_TIMEOUT,
            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=2),
        )
    except ActivityError:
        return HighlightSourceResult(source_name=source_name, found=None, failed=True)


async def _resolve_pins(inputs: ComputeHighlightsInputs) -> ResolvePinsResult:
    try:
        result = await temporalio.workflow.execute_activity(
            resolve_pins_activity,
            ResolvePinsInputs(
                team_id=inputs.team_id,
                user_id=inputs.user_id,
                local_day=inputs.local_day,
                scopes=inputs.scopes,
                pins=inputs.pins,
                highlights_id=inputs.highlights_id,
            ),
            start_to_close_timeout=HIGHLIGHT_SOURCE_TIMEOUT,
            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
        )
    except ActivityError:
        return ResolvePinsResult(found="[]", failed=True)
    return result


WRAPPED_STEP_TIMEOUT = timedelta(seconds=60)
# One retry of the event counts, the largest query, has to fit before the run is given up as stale.
WRAPPED_STATS_TIMEOUT = timedelta(minutes=6)
# A script of every scene has 27 lines, and the voice takes a few seconds for each one.
WRAPPED_VOICE_TIMEOUT = timedelta(minutes=5)
_WRAPPED_RETRIES = temporalio.common.RetryPolicy(maximum_attempts=2)
_NO_RETRY = temporalio.common.RetryPolicy(maximum_attempts=1)


@temporalio.workflow.defn(name=WRAPPED_WORKFLOW_NAME)
class ComputeTodayWrappedWorkflow(PostHogWorkflow):
    inputs_cls = ComputeWrappedInputs

    @temporalio.workflow.run
    async def run(self, inputs: ComputeWrappedInputs) -> None:
        try:
            products = await temporalio.workflow.execute_activity(
                detect_wrapped_products_activity,
                inputs,
                start_to_close_timeout=WRAPPED_STEP_TIMEOUT,
                retry_policy=_WRAPPED_RETRIES,
            )
            await temporalio.workflow.execute_activity(
                fetch_wrapped_stats_activity,
                WrappedStatsInputs(team_id=inputs.team_id, wrapped_id=inputs.wrapped_id, products=products),
                start_to_close_timeout=WRAPPED_STATS_TIMEOUT,
                retry_policy=_WRAPPED_RETRIES,
            )
            await temporalio.workflow.execute_activity(
                write_wrapped_narration_activity,
                inputs,
                start_to_close_timeout=WRAPPED_STEP_TIMEOUT,
                retry_policy=_WRAPPED_RETRIES,
            )
            await _voice_wrapped(inputs)
            await temporalio.workflow.execute_activity(
                finalize_wrapped_activity,
                inputs,
                start_to_close_timeout=FINALIZE_HIGHLIGHTS_TIMEOUT,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
        except ActivityError:
            await temporalio.workflow.execute_activity(
                fail_wrapped_activity,
                inputs,
                start_to_close_timeout=FINALIZE_HIGHLIGHTS_TIMEOUT,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=3),
            )
            raise


async def _voice_wrapped(inputs: ComputeWrappedInputs) -> None:
    # A retry would pay for every clip again, and the Wrapped plays without a voice.
    try:
        await temporalio.workflow.execute_activity(
            voice_wrapped_narration_activity,
            inputs,
            start_to_close_timeout=WRAPPED_VOICE_TIMEOUT,
            retry_policy=_NO_RETRY,
        )
    except ActivityError:
        pass
