"""The rasterize steps that read or record an exported asset, which exports owns and reaches through its facade."""

from datetime import timedelta

from django.conf import settings

import structlog
from pydantic import ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.storage import object_storage

from products.exports.backend.facade.api_renders import (
    complete_asset_render,
    is_valid_session_recording_id,
    record_asset_render_failure,
    report_asset_render_events,
    start_asset_render,
)
from products.exports.backend.facade.contracts import AssetRender, AssetRenderEvent, AssetRenderNotAllowedError
from products.session_replay.backend.facade.contracts import (
    RASTERIZE_RENDER_MAX_ATTEMPTS,
    RASTERIZE_RENDER_TIMEOUT,
    BuildRasterizationResult,
    FinalizeRasterizationInput,
    InactivityPeriod,
    RasterizationActivityOutput,
    RecordRasterizationFailureInput,
)
from products.session_replay.backend.recordings.recording_api_jwt import (
    mint_recording_api_token,
    recording_api_jwt_enabled,
)

from ..render_input import rasterization_input_from_context
from ..storage_keys import content_location_from_s3_uri
from ..types import compute_params_fingerprint, navigation_from_export_context

logger = structlog.get_logger(__name__)

# The rasterizer relays one token across an entire render and cannot re-mint, so it must outlive the
# whole Node activity envelope. Derive the lifetime from the activity's actual retry envelope (shared
# constants in ..types) plus a 1h buffer for queue wait/backoff, so bumping the retry policy can't
# silently leave the token expiring mid-render. Still a read-only, single-team token (a big
# improvement over the unscoped shared secret it replaces).
_RASTERIZE_TOKEN_TTL = RASTERIZE_RENDER_TIMEOUT * RASTERIZE_RENDER_MAX_ATTEMPTS + timedelta(hours=1)

_RENDER_FINGERPRINT_KEY = "render_fingerprint"

_PERSISTED_OUTPUT_FIELDS: frozenset[str] = frozenset(
    {"video_duration_s", "playback_speed", "truncated", "file_size_bytes", "inactivity_periods"}
)


@activity.defn
def build_rasterization_input(exported_asset_id: int) -> BuildRasterizationResult:
    try:
        asset = start_asset_render(exported_asset_id)
    except AssetRenderNotAllowedError as error:
        raise ApplicationError(str(error), non_retryable=True) from error
    ctx = asset.export_context

    session_id = ctx.get("session_recording_id")
    if not session_id:
        # non_retryable: the asset's export_context is permanently invalid; retrying re-reads the
        # same row, and the eventual workflow failure would wrongly mark the session as stuck.
        raise ApplicationError(
            f"ExportedAsset {exported_asset_id} has no session_recording_id in export_context", non_retryable=True
        )
    # Assets reach this activity from several writers, not all of them behind the exports serializer,
    # so the id is re-checked here before it becomes part of an internal recording API path.
    if not isinstance(session_id, str) or not is_valid_session_recording_id(session_id):
        # Logged as well as raised so a session id we reject wrongly is greppable, not just a failed render.
        logger.warning("rasterize.malformed_session_recording_id", asset_id=exported_asset_id)
        raise ApplicationError(
            f"ExportedAsset {exported_asset_id} has a malformed session_recording_id", non_retryable=True
        )

    s3_key_prefix = (
        f"{settings.OBJECT_STORAGE_EXPORTS_FOLDER}/{asset.output_format}/team-{asset.team_id}/task-{asset.asset_id}"
    )

    # The rasterizer relays this token on every block request and has no other recording-api
    # credential, so a render without one cannot fetch a single block.
    if not recording_api_jwt_enabled():
        raise ApplicationError("RECORDING_API_JWT_SECRET is not configured", non_retryable=True)
    recording_api_token = mint_recording_api_token(asset.team_id, "read", ttl=_RASTERIZE_TOKEN_TTL)

    activity_input = rasterization_input_from_context(
        ctx,
        team_id=asset.team_id,
        session_id=session_id,
        s3_bucket=settings.OBJECT_STORAGE_BUCKET,
        s3_key_prefix=s3_key_prefix,
        output_format=asset.output_format,
        recording_api_token=recording_api_token,
    )

    fingerprint = compute_params_fingerprint(activity_input)

    cached = _try_synthesize_cached_output(asset, fingerprint)
    if cached is not None:
        # A cache hit returns straight to the workflow without reaching finalize_rasterization, so
        # this is the only place it can report an outcome. Both events fire so started/succeeded
        # counts stay comparable.
        report_asset_render_events(
            asset.asset_id,
            [
                AssetRenderEvent(event="export started", properties={"cached": True}),
                AssetRenderEvent(event="export succeeded", properties={"cached": True}),
            ],
        )
        return BuildRasterizationResult(cached_output=cached, render_fingerprint=fingerprint)

    report_asset_render_events(
        asset.asset_id,
        [
            AssetRenderEvent(
                event="export started",
                properties={
                    "playback_speed": activity_input.playback_speed,
                    "recording_fps": activity_input.recording_fps,
                    "output_format": asset.output_format,
                },
            )
        ],
    )

    return BuildRasterizationResult(activity_input=activity_input, render_fingerprint=fingerprint)


def _try_synthesize_cached_output(asset: AssetRender, fingerprint: str) -> RasterizationActivityOutput | None:
    ctx = asset.export_context
    if not asset.content_location:
        return None
    if ctx.get(_RENDER_FINGERPRINT_KEY) != fingerprint:
        return None
    # head_object returns None on 404 or any error — re-render in both cases.
    if object_storage.head_object(file_key=asset.content_location) is None:
        logger.info(
            "rasterize.cache.s3_missing_or_unreachable",
            asset_id=asset.asset_id,
            content_location=asset.content_location,
        )
        return None

    missing_fields = [f for f in _PERSISTED_OUTPUT_FIELDS if f not in ctx]
    if missing_fields:
        logger.info(
            "rasterize.cache.export_context_missing_fields",
            asset_id=asset.asset_id,
            missing_fields=missing_fields,
        )
        return None

    try:
        return _cached_output(asset)
    except ValidationError:
        # A malformed cached context is a cache miss, not a reason to fail the render.
        logger.info("rasterize.cache.export_context_unreadable", asset_id=asset.asset_id)
        return None


def _cached_output(asset: AssetRender) -> RasterizationActivityOutput:
    ctx = asset.export_context
    raw_periods = ctx.get("inactivity_periods") or []
    inactivity_periods = (
        [InactivityPeriod.model_validate(p) for p in raw_periods] if isinstance(raw_periods, list) else []
    )
    return RasterizationActivityOutput.model_validate(
        {
            "s3_uri": f"s3://{settings.OBJECT_STORAGE_BUCKET}/{asset.content_location}",
            "video_duration_s": ctx["video_duration_s"],
            "playback_speed": ctx["playback_speed"],
            "show_metadata_footer": bool(ctx.get("show_metadata_footer", False)),
            "footer_height_px": ctx.get("footer_height_px") or 0,
            "truncated": bool(ctx["truncated"]),
            "inactivity_periods": inactivity_periods,
            "navigation": navigation_from_export_context(ctx),
            "file_size_bytes": ctx["file_size_bytes"],
        }
    )


@activity.defn
def finalize_rasterization(inputs: FinalizeRasterizationInput) -> None:
    result = inputs.result
    content_location = content_location_from_s3_uri(result.s3_uri)

    complete_asset_render(
        inputs.exported_asset_id,
        content_location=content_location,
        export_context_updates={
            **result.model_dump(
                mode="json",
                include={
                    "video_duration_s",
                    "playback_speed",
                    "footer_height_px",
                    "truncated",
                    "file_size_bytes",
                    "inactivity_periods",
                },
            ),
            _RENDER_FINGERPRINT_KEY: inputs.render_fingerprint,
        },
        system_export_context_updates={"navigation": [change.model_dump(mode="json") for change in result.navigation]},
        succeeded_properties={
            "cached": False,
            "duration_ms": round(result.timings.total_s * 1000, 2),
            "video_duration_s": result.video_duration_s,
            "file_size_bytes": result.file_size_bytes,
            "truncated": result.truncated,
        },
    )

    logger.info(
        "rasterization_finalized",
        asset_id=inputs.exported_asset_id,
        content_location=content_location,
        video_duration_s=result.video_duration_s,
        file_size_bytes=result.file_size_bytes,
        render_fingerprint=inputs.render_fingerprint,
    )


@activity.defn
def record_rasterization_failure(inputs: RecordRasterizationFailureInput) -> None:
    record_asset_render_failure(
        inputs.exported_asset_id, error_code=inputs.error_code, error_message=inputs.error_message
    )
