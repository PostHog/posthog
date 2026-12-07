"""The call_scanner_provider activity: load the scan's inputs and run it."""

import asyncio
from uuid import UUID

import structlog
from asgiref.sync import sync_to_async
from temporalio import activity

from posthog.models import Team
from posthog.temporal.common.heartbeat import Heartbeater

from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.consent import is_ai_data_processing_approved
from products.replay_vision.backend.core.scanners.base import BaseScanner
from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.scope.load import experiment_id_of
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.errors import ConsentWithdrawnError, FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.gemini import classify_gemini_error, describe_gemini_error
from products.replay_vision.backend.temporal.network_capture import SessionNetworkPayload
from products.replay_vision.backend.temporal.scanners import scanner_from_snapshot
from products.replay_vision.backend.temporal.state import load_scanner_llm_inputs, load_session_network
from products.replay_vision.backend.temporal.types import (
    CallScannerProviderInputs,
    ScannerCallOutput,
    ScannerLlmInputs,
    ScannerSnapshot,
)
from products.replay_vision.backend.temporal.video_clock import VideoClock, video_clock_from_export_context
from products.session_replay.backend.facade.api import navigation_from_export_context
from products.session_replay.backend.facade.contracts import NavigationChange

from . import scan_context, scan_result

logger = structlog.get_logger(__name__)


@activity.defn
@track_activity()
async def call_scanner_provider_activity(inputs: CallScannerProviderInputs) -> ScannerCallOutput:
    """Run the scanner conversation against the uploaded video + cached events; validate, finalize, return the output."""
    # Background heartbeats let Temporal detect a dead worker in ~2 min instead of the full 20-min timeout.
    async with Heartbeater(factor=4):
        try:
            return await _call_scanner_provider(inputs)
        except Exception as e:
            # Classify at the activity boundary, not inside the mission, so the cached-run fallback below can
            # inspect the raw provider error and decide which layer owns the retry.
            kind = classify_gemini_error(e)
            if kind is None:
                raise
            # The raw error body can quote request content (prompt text), so it stays out of both the
            # user-visible error_reason and the logs; code + status carry the diagnostic signal.
            logger.warning(
                "replay_vision.call_scanner_provider.provider_error",
                kind=kind.value,
                error_type=type(e).__name__,
                code=getattr(e, "code", None),
                status=getattr(e, "status", None),
            )
            raise ScannerFailureError(describe_gemini_error(e), kind=kind) from e


async def _call_scanner_provider(inputs: CallScannerProviderInputs) -> ScannerCallOutput:
    # Re-check consent right before the provider generation — a separate egress step from the upload, so revocation
    # in the window between them must still abort before any recording data reaches the model. Fail closed.
    if not await sync_to_async(is_ai_data_processing_approved)(inputs.team_id):
        raise ConsentWithdrawnError("AI data processing consent was withdrawn before this recording could be analyzed")

    snapshot, team_name, llm_inputs, network_payload = await asyncio.gather(
        sync_to_async(_load_snapshot)(inputs.observation_id, inputs.team_id),
        sync_to_async(_load_team_name)(inputs.team_id),
        _load_llm_inputs(inputs.observation_id),
        _load_network_payload(inputs.observation_id),
    )
    scanner: BaseScanner = scanner_from_snapshot(snapshot)
    scanner = await scan_context._inject_known_freeform_tags(scanner, inputs)
    scanner = await scan_context._inject_learned_rules(scanner, snapshot, inputs.team_id)
    scanner = await scan_context._apply_experiment_scan_context(scanner, inputs, experiment_id_of(snapshot))
    video_clock, navigation = await sync_to_async(_load_render)(
        inputs.team_id, inputs.exported_asset_id, llm_inputs.metadata.duration_seconds
    )
    return await scan_result.run_scan(
        snapshot=snapshot,
        scanner=scanner,
        llm_inputs=llm_inputs,
        team_name=team_name,
        file_uri=inputs.file_uri,
        mime_type=inputs.mime_type,
        team_id=inputs.team_id,
        video_clock=video_clock,
        navigation=navigation,
        network_payload=network_payload,
        # The observation id, so every step, the lookup round, and retry of a scan reads as a single LLM
        # analytics conversation and the observation id doubles as the trace search key.
        trace_id=str(inputs.observation_id),
    )


# A render cuts whole inactive stretches, so anything under this is encoder rounding rather than a cut.
_UNCUT_TOLERANCE_S = 2.0


def _load_render(
    team_id: int, exported_asset_id: int, session_duration_s: float | None
) -> tuple[VideoClock, list[NavigationChange]]:
    """The clock for the video this scan is about to read, and the page and tab changes it shows, from the asset
    the rasterizer rendered.

    An asset predating the cut map leaves the clock unknown. The model cites video seconds, so assuming
    nothing was cut would put every citation early by the cut time, which is the failure this conversion
    exists to prevent and an invisible one. The durations settle it: a video as long as its session lost
    nothing. Refuse rather than emit timestamps we know we cannot place.
    """
    asset = ExportedAsset.objects.filter(team_id=team_id, pk=exported_asset_id).first()
    export_context = asset.export_context if asset else None
    navigation = navigation_from_export_context(export_context)
    clock = video_clock_from_export_context(export_context)
    if clock is not None:
        return clock, navigation

    video_duration_s = (asset.export_context or {}).get("video_duration_s") if asset else None
    # Compared both ways: a shorter video lost stretches, and one longer than its own session does not
    # describe this recording either. Only lengths that agree prove nothing was cut.
    if (
        video_duration_s is not None
        and session_duration_s
        and abs(session_duration_s - video_duration_s) <= _UNCUT_TOLERANCE_S
    ):
        return VideoClock(spans=()), navigation

    logger.warning(
        "replay_vision.video_clock.missing_cut_map",
        team_id=team_id,
        exported_asset_id=exported_asset_id,
        video_duration_s=video_duration_s,
        session_duration_s=session_duration_s,
    )
    raise ScannerFailureError(
        "The rendered video has no inactivity map, so cited moments cannot be placed in the recording",
        kind=FailureKind.INTERNAL_ERROR,
    )


def _load_snapshot(observation_id: UUID, team_id: int) -> ScannerSnapshot:
    raw = (
        ReplayObservation.objects.filter(pk=observation_id, team_id=team_id)
        .values_list("scanner_snapshot", flat=True)
        .first()
    )
    if raw is None:
        raise ScannerFailureError(
            f"ReplayObservation {observation_id} not found for team {team_id}", kind=FailureKind.INTERNAL_ERROR
        )
    return ScannerSnapshot.load_for(observation_id, raw)


def _load_team_name(team_id: int) -> str:
    try:
        return Team.objects.values_list("name", flat=True).get(pk=team_id)
    except Team.DoesNotExist:
        raise ScannerFailureError(f"Team {team_id} not found", kind=FailureKind.INTERNAL_ERROR)


async def _load_llm_inputs(observation_id: UUID) -> ScannerLlmInputs:
    payload = await load_scanner_llm_inputs(str(observation_id))
    if payload is None:
        raise ScannerFailureError(
            f"ScannerLlmInputs missing in Redis for observation {observation_id}", kind=FailureKind.INTERNAL_ERROR
        )
    return payload


async def _load_network_payload(observation_id: UUID) -> SessionNetworkPayload | None:
    """Read the session's captured network requests, or None when there are none to read.

    Network data is a side input, so a missing key is normal rather than an error: the scan may predate the
    activity that writes it, or the activity may have stored nothing. The scan runs either way.
    """
    try:
        return await load_session_network(str(observation_id))
    except Exception:
        logger.warning("replay_vision.call_scanner_provider.network_payload_failed", exc_info=True)
        return None
