"""A whole mission over the cached video: attempts, passes and the video cache."""

import math
import functools
from dataclasses import replace
from typing import Any

import structlog
from google.genai import (
    Client as GoogleGenAIClient,
    types,
)
from pydantic import BaseModel

from posthog.dataclasses import frozen

from products.replay_vision.backend.core.scanners.base import (
    STEP_CORE,
    STEP_SIGNALS,
    BaseScanner,
    BaseScannerOutput,
    MissionStep,
    SignalFinding,
    SignalsResponse,
    render_signals_instruction,
)
from products.replay_vision.backend.gemini_client import AI_PRODUCT, replay_gemini_client
from products.replay_vision.backend.temporal.errors import FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.events_tool import build_events_index
from products.replay_vision.backend.temporal.gemini import classify_gemini_error, is_gateway_refusal
from products.replay_vision.backend.temporal.lookups import LookupPlan, render_plan_instruction, run_lookups
from products.replay_vision.backend.temporal.metrics import (
    record_events_tool_call,
    record_lookup_plan,
    record_mission_pass,
    record_network_state,
    record_network_tool_call,
    record_tool_round,
)
from products.replay_vision.backend.temporal.network_tool import NetworkIndex
from products.replay_vision.backend.temporal.types import ScannerLlmInputs, ScannerSnapshot
from products.replay_vision.backend.temporal.video_clock import VideoClock

from . import mission_steps

logger = structlog.get_logger(__name__)


# One clean re-ask after a validation failure. The per-step re-prompt above retries inside the same conversation,
# where the model stays anchored on the answer it just got wrong; a fresh conversation is an independent draw.
_MAX_MISSION_ATTEMPTS = 2

# Cache TTL: a scan is a handful of turns and finishes in minutes; well under this.
_VIDEO_CACHE_TTL = "900s"


@frozen
class _MissionOutcome:
    """What one scan produced: the finalized output and the side-mission findings."""

    finalized: BaseScannerOutput
    signals: list[SignalFinding]
    thumbnail_video_s: int | None = None
    key_moment_video_s: int | None = None
    # The core turn's raw answer, for fields the scanner still has to move onto the session clock.
    core_response: BaseModel | None = None


async def _run_mission(
    *,
    scanner: BaseScanner,
    snapshot: ScannerSnapshot,
    video_part: types.Part,
    preamble_text: str,
    team_id: int,
    llm_inputs: ScannerLlmInputs,
    video_clock: VideoClock,
    trace_id: str,
    network_index: NetworkIndex | None = None,
) -> _MissionOutcome:
    """Cache the video, run every mission step (the core step after its lookup round), then assemble the output +
    side-mission findings.

    Caching is best-effort: a video too short to cache (or any cache hiccup) falls back to sending it inline, and a
    cached run that fails for a non-validation reason is retried inline once before giving up.
    """
    # Attribute every scanner generation to Replay Vision in LLM analytics so costs and traces roll up to the product.
    properties = {
        "ai_product": AI_PRODUCT,
        "feature": "scanner",
        "scanner_type": snapshot.scanner_type.value,
        "team_id": team_id,
    }

    model = f"models/{snapshot.model}"
    metric_labels = {
        "provider": snapshot.provider,
        "model": snapshot.model,
        "scanner_type": snapshot.scanner_type.value,
    }

    events_index = build_events_index(llm_inputs, video_clock)
    network_index = network_index if network_index is not None else NetworkIndex(offsets=[], requests=[])
    scanner_type = snapshot.scanner_type.value
    record_network_state(scanner_type, network_index.state())

    def look_up(plan: LookupPlan | None) -> list[dict[str, Any]]:
        if plan is None:
            record_lookup_plan(scanner_type, snapshot.model, "failed")
            return []
        record_lookup_plan(scanner_type, snapshot.model, "planned" if plan.lookups else "empty")
        if plan.lookups:
            record_tool_round(scanner_type, snapshot.model, len(plan.lookups))
        for lookup in plan.lookups:
            record = record_network_tool_call if lookup.source == "network" else record_events_tool_call
            record(scanner_type, snapshot.model)
        return run_lookups(plan, events_index=events_index, network_index=network_index)

    signal_duration_s = video_clock.citable_duration_s(llm_inputs.metadata.duration_seconds)
    network_available = network_index.has_requests()
    steps: list[MissionStep] = []
    for step in scanner.mission_steps():
        if step.name == STEP_CORE:
            step = replace(
                step,
                plan_instruction=render_plan_instruction(
                    step.instruction, network_available=network_available, emits_signals=scanner.emits_signals
                ),
            )
        elif step.name == STEP_SIGNALS:
            step = replace(
                step,
                instruction=render_signals_instruction(_last_video_second(signal_duration_s)),
                validate=functools.partial(_validate_signal_timestamps, duration_seconds=signal_duration_s),
            )
        steps.append(step)

    gemini = replay_gemini_client(properties=properties)
    run = functools.partial(
        mission_steps._run_steps,
        client=gemini,
        model=model,
        steps=steps,
        video_part=video_part,
        preamble_text=preamble_text,
        team_id=team_id,
        metric_labels=metric_labels,
        trace_id=trace_id,
        look_up=look_up,
    )
    cache = None
    try:
        cache = await _maybe_create_video_cache(gemini.raw, model, video_part, preamble_text)
        step_outputs = await _run_mission_attempts(run=run, cache=cache, model=snapshot.model)
    finally:
        if cache is not None:
            await _delete_video_cache(gemini.raw, cache.name)
        await gemini.aclose()

    finalized, signals = scanner.assemble(step_outputs)
    return _MissionOutcome(
        finalized=finalized,
        signals=signals,
        thumbnail_video_s=getattr(step_outputs.get(STEP_CORE), "thumbnail_t", None),
        key_moment_video_s=getattr(step_outputs.get(STEP_CORE), "key_moment_t", None),
        core_response=step_outputs.get(STEP_CORE),
    )


def _last_video_second(duration_seconds: float | None) -> int | None:
    """The largest whole second `_validate_signal_timestamps` accepts, or None when it accepts none."""
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return None
    return math.floor(duration_seconds)


def _validate_signal_timestamps(output: BaseModel, *, duration_seconds: float | None) -> str | None:
    """`duration_seconds` is the video's length: signals are reported in video time."""
    if not isinstance(output, SignalsResponse) or not output.signals:
        return None
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return "Recording duration is unavailable. Return an empty signals list."
    if any(signal.end_time > duration_seconds for signal in output.signals):
        return (
            f"Signal timestamps must not exceed video second {math.floor(duration_seconds)}. "
            "Use timestamps visible in the recording, or omit the finding. Do not clamp timestamps."
        )
    return None


async def _run_mission_attempts(*, run: Any, cache: Any | None, model: str) -> dict[str, BaseModel]:
    """Run the mission, re-asking once from a clean conversation when a required step failed validation."""
    for attempt in range(1, _MAX_MISSION_ATTEMPTS):
        try:
            return await _run_pass(run=run, cache=cache, model=model)
        except ScannerFailureError as exc:
            if exc.kind is not FailureKind.VALIDATION_FAILED:
                raise
            logger.warning(
                "replay_vision.call_scanner_provider.mission_retry_after_validation_failure",
                model=model,
                attempt=attempt,
                error=str(exc),
            )
    return await _run_pass(run=run, cache=cache, model=model)


async def _run_pass(*, run: Any, cache: Any | None, model: str) -> dict[str, BaseModel]:
    """One mission pass over the cached prefix, falling back to an inline video when the cached request itself fails."""
    if cache is None:
        record_mission_pass(model=model, path="inline")
        return await run(cache_name=None)
    record_mission_pass(model=model, path="cached")
    try:
        return await run(cache_name=cache.name)
    except ScannerFailureError:
        raise  # a required step genuinely couldn't be satisfied, so re-running won't help.
    except Exception as exc:
        # Retryable errors go to the Temporal retry, which backs off; an inline re-run would re-spend the video
        # tokens. A gateway refusal would refuse the inline run too.
        kind = classify_gemini_error(exc)
        if (kind is not None and kind.is_retryable) or is_gateway_refusal(exc):
            raise
        # The cached request failed some other way (a stale cache reference, an unrecognized error), so retry
        # inline once. Capture the cause: this fallback fires often enough that we need to know whether it's
        # the cached-content + response-schema combination or something new.
        logger.warning(
            "replay_vision.video_cache.run_failed_retrying_inline",
            model=model,
            error=str(exc),
            error_type=type(exc).__name__,
            exc_info=True,
        )
        record_mission_pass(model=model, path="inline_fallback")
        return await run(cache_name=None)


async def _maybe_create_video_cache(
    cache_client: GoogleGenAIClient,
    model: str,
    video_part: types.Part,
    preamble_text: str,
) -> Any | None:
    """Cache the video + preamble once so the steps reuse them. None on any failure (e.g. too short to cache)."""
    try:
        return await cache_client.aio.caches.create(
            model=model,
            config=types.CreateCachedContentConfig(
                contents=[types.Content(role="user", parts=[video_part, types.Part(text=preamble_text)])],
                ttl=_VIDEO_CACHE_TTL,
            ),
        )
    except Exception as e:
        logger.info("replay_vision.video_cache.skipped", error=str(e))
        return None


async def _delete_video_cache(cache_client: GoogleGenAIClient, name: str) -> None:
    try:
        await cache_client.aio.caches.delete(name=name)
    except Exception as e:
        # TTL reaps it regardless; a delete failure is not worth surfacing.
        logger.info("replay_vision.video_cache.delete_failed", error=str(e))
