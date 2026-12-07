"""Per-scanner sweep: query candidates, dispatch ABANDONed apply-scanner children, advance watermark."""

import asyncio
import datetime as dt

import temporalio.workflow as wf
from temporalio import common

from posthog.temporal.common.base import PostHogWorkflow

with wf.unsafe.imports_passed_through():
    pass

from products.replay_vision.backend.models.replay_observation import ObservationTrigger
from products.replay_vision.backend.temporal.activities.advance_scanner_watermark import (
    advance_scanner_watermark_activity,
)
from products.replay_vision.backend.temporal.activities.sweep_scanner_tick import sweep_scanner_tick_activity
from products.replay_vision.backend.temporal.apply_child import start_apply_scanner_child
from products.replay_vision.backend.temporal.constants import (
    SWEEP_SCANNER_TICK_SCHEDULE_TO_CLOSE,
    SWEEP_SCANNER_TICK_TIMEOUT,
    SWEEP_SCANNER_WORKFLOW_NAME,
)
from products.replay_vision.backend.temporal.sweep_types import (
    CandidateSessionPayload,
    FindScannerCandidatesOutput,
    SweepScannerInputs,
    watermark_advance,
)
from products.replay_vision.backend.temporal.types import ApplyScannerInputs

# Retries target fast ClickHouse admission rejections (code 202). The waits are long enough for a
# burst to drain, so retries do not take the slots that free up first from API queries.
_FIND_RETRY_POLICY = common.RetryPolicy(
    initial_interval=dt.timedelta(seconds=30),
    backoff_coefficient=2.0,
    maximum_interval=dt.timedelta(seconds=120),
    maximum_attempts=3,
)


@wf.defn(name=SWEEP_SCANNER_WORKFLOW_NAME)
class SweepScannerWorkflow(PostHogWorkflow):
    inputs_cls = SweepScannerInputs

    @wf.run
    async def run(self, inputs: SweepScannerInputs) -> None:
        tick = await wf.execute_activity(
            sweep_scanner_tick_activity,
            inputs,
            start_to_close_timeout=SWEEP_SCANNER_TICK_TIMEOUT,
            schedule_to_close_timeout=SWEEP_SCANNER_TICK_SCHEDULE_TO_CLOSE,
            retry_policy=_FIND_RETRY_POLICY,
        )
        if tick.dispatch is not None:
            await self._dispatch_and_advance(inputs, tick.dispatch)

    async def _dispatch_and_advance(self, inputs: SweepScannerInputs, find_result: FindScannerCandidatesOutput) -> None:
        # A no-op when both lists are empty. First failure aborts the gather and skips the advance;
        # UNIQUE(scanner_id, session_id) dedups retries. Priming samples everything, so the tick's
        # balanced rates describe only the fast and deep candidates.
        await asyncio.gather(
            *(
                self._start_child(inputs, c, find_result.variant_sampling_rates)
                for c in (*find_result.candidates, *find_result.deep_candidates)
            ),
            *(self._start_child(inputs, c, None) for c in find_result.priming_candidates),
        )

        advance = watermark_advance(inputs.scanner_id, find_result)
        if advance is None:
            return
        await wf.execute_activity(
            advance_scanner_watermark_activity,
            advance,
            start_to_close_timeout=dt.timedelta(seconds=30),
            retry_policy=common.RetryPolicy(maximum_attempts=3),
        )

    async def _start_child(
        self,
        inputs: SweepScannerInputs,
        candidate: CandidateSessionPayload,
        variant_sampling_rates: dict[str, float] | None,
    ) -> None:
        await start_apply_scanner_child(
            ApplyScannerInputs(
                scanner_id=inputs.scanner_id,
                session_id=candidate.session_id,
                team_id=inputs.team_id,
                triggered_by=ObservationTrigger.SCHEDULE,
                variant_sampling_rates=variant_sampling_rates,
            )
        )
