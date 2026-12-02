from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import close_old_connections, transaction

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.ph_client import ph_background_capture
from posthog.session_recordings.recordings.recording_api_jwt import mint_recording_api_token, recording_api_jwt_enabled
from posthog.storage import object_storage

from products.exports.backend.analytics import capture_export_event
from products.exports.backend.models.exported_asset import ExportedAsset, is_valid_session_recording_id
from products.exports.backend.source_authentication import assert_export_authorization
from products.session_replay.backend.facade.api import (
    compute_params_fingerprint,
    content_location_from_s3_uri,
    navigation_from_export_context,
    rasterization_input_from_context,
)
from products.session_replay.backend.facade.contracts import (
    RASTERIZE_RENDER_MAX_ATTEMPTS,
    RASTERIZE_RENDER_TIMEOUT,
    BuildRasterizationResult,
    FinalizeRasterizationInput,
    InactivityPeriod,
    RasterizationActivityOutput,
)

logger = structlog.get_logger(__name__)

# The rasterizer relays one token across an entire render and cannot re-mint, so it must outlive the
# whole Node activity envelope. Derive the lifetime from the activity's actual retry envelope (shared
# constants in ..types) plus a 1h buffer for queue wait/backoff, so bumping the retry policy can't
# silently leave the token expiring mid-render. Still a read-only, single-team token (a big
# improvement over the unscoped shared secret it replaces).
_RASTERIZE_TOKEN_TTL = RASTERIZE_RENDER_TIMEOUT * RASTERIZE_RENDER_MAX_ATTEMPTS + timedelta(hours=1)

_RENDER_FINGERPRINT_KEY = "render_fingerprint"

# Fields cleared when a render succeeds, so a row that failed and was re-rendered doesn't keep
# showing the old reason next to its content.
_FAILURE_FIELDS = ["exception", "exception_type", "failure_type"]
_PERSISTED_OUTPUT_FIELDS: frozenset[str] = frozenset(
    {"video_duration_s", "playback_speed", "truncated", "file_size_bytes", "inactivity_periods"}
)


def report_export_event(asset: ExportedAsset, event: str, **properties: Any) -> None:
    """Report an export lifecycle event through the client suited to a long-lived worker."""
    capture_export_event(asset, event, ph_background_capture(), **properties)


@activity.defn
def build_rasterization_input(exported_asset_id: int) -> BuildRasterizationResult:
    close_old_connections()

    asset = ExportedAsset.objects.select_related("team__organization", "created_by").get(pk=exported_asset_id)
    try:
        assert_export_authorization(asset)
    except ValueError as error:
        raise ApplicationError(str(error), non_retryable=True) from error
    ctx = asset.export_context or {}

    session_id = ctx.get("session_recording_id")
    if not session_id:
        # non_retryable: the asset's export_context is permanently invalid; retrying re-reads the
        # same row, and the eventual workflow failure would wrongly mark the session as stuck.
        raise ApplicationError(
            f"ExportedAsset {exported_asset_id} has no session_recording_id in export_context", non_retryable=True
        )
    # Assets reach this activity from several writers, not all of them behind the exports serializer,
    # so the id is re-checked here before it becomes part of an internal recording API path.
    if not is_valid_session_recording_id(session_id):
        # Logged as well as raised so a session id we reject wrongly is greppable, not just a failed render.
        logger.warning("rasterize.malformed_session_recording_id", asset_id=exported_asset_id)
        raise ApplicationError(
            f"ExportedAsset {exported_asset_id} has a malformed session_recording_id", non_retryable=True
        )

    output_format = ExportedAsset.RASTERIZED_FORMATS.get(asset.export_format, "mp4")

    s3_key_prefix = f"{settings.OBJECT_STORAGE_EXPORTS_FOLDER}/{output_format}/team-{asset.team_id}/task-{asset.id}"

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
        output_format=output_format,
        recording_api_token=recording_api_token,
    )

    fingerprint = compute_params_fingerprint(activity_input)

    cached = _try_synthesize_cached_output(asset, ctx, fingerprint)
    if cached is not None:
        # A cache hit returns straight to the workflow without reaching finalize_rasterization, so
        # this is the only place it can report an outcome. Both events fire so started/succeeded
        # counts stay comparable.
        report_export_event(asset, "export started", cached=True)
        report_export_event(asset, "export succeeded", cached=True)
        return BuildRasterizationResult(cached_output=cached, render_fingerprint=fingerprint)

    report_export_event(
        asset,
        "export started",
        playback_speed=activity_input.playback_speed,
        recording_fps=activity_input.recording_fps,
        output_format=output_format,
    )

    return BuildRasterizationResult(activity_input=activity_input, render_fingerprint=fingerprint)


def _try_synthesize_cached_output(
    asset: ExportedAsset, ctx: dict, fingerprint: str
) -> RasterizationActivityOutput | None:
    if not asset.content_location:
        return None
    if ctx.get(_RENDER_FINGERPRINT_KEY) != fingerprint:
        return None
    # head_object returns None on 404 or any error — re-render in both cases.
    if object_storage.head_object(file_key=asset.content_location) is None:
        logger.info(
            "rasterize.cache.s3_missing_or_unreachable",
            asset_id=asset.id,
            content_location=asset.content_location,
        )
        return None

    missing_fields = [f for f in _PERSISTED_OUTPUT_FIELDS if f not in ctx]
    if missing_fields:
        logger.info(
            "rasterize.cache.export_context_missing_fields",
            asset_id=asset.id,
            missing_fields=missing_fields,
        )
        return None

    inactivity_periods = [InactivityPeriod.model_validate(p) for p in ctx.get("inactivity_periods") or []]

    return RasterizationActivityOutput(
        s3_uri=f"s3://{settings.OBJECT_STORAGE_BUCKET}/{asset.content_location}",
        video_duration_s=float(ctx["video_duration_s"]),
        playback_speed=float(ctx["playback_speed"]),
        show_metadata_footer=bool(ctx.get("show_metadata_footer", False)),
        footer_height_px=int(ctx.get("footer_height_px") or 0),
        truncated=bool(ctx["truncated"]),
        inactivity_periods=inactivity_periods,
        navigation=navigation_from_export_context(ctx),
        file_size_bytes=int(ctx["file_size_bytes"]),
    )


@activity.defn
def finalize_rasterization(inputs: FinalizeRasterizationInput) -> None:
    close_old_connections()
    result = inputs.result

    # Row lock serializes the JSONB read-modify-write against prep_session_video_asset_activity.
    with transaction.atomic():
        asset = (
            ExportedAsset.objects.select_related("team__organization", "created_by")
            .select_for_update(of=("self",))
            .get(pk=inputs.exported_asset_id)
        )
        asset.content_location = content_location_from_s3_uri(result.s3_uri)

        if asset.export_context is None:
            asset.export_context = {}
        asset.export_context.update(
            result.model_dump(
                include={
                    "video_duration_s",
                    "playback_speed",
                    "footer_height_px",
                    "truncated",
                    "file_size_bytes",
                    "inactivity_periods",
                }
            )
        )
        # The URLs a session visited stay on system renders, which the exports API never lists to users.
        if asset.is_system:
            asset.export_context["navigation"] = [change.model_dump() for change in result.navigation]
        asset.export_context[_RENDER_FINGERPRINT_KEY] = inputs.render_fingerprint

        asset.exception = None
        asset.exception_type = None
        asset.failure_type = None

        asset.save(update_fields=["content_location", "export_context", *_FAILURE_FIELDS])

    logger.info(
        "rasterization_finalized",
        asset_id=asset.id,
        content_location=asset.content_location,
        video_duration_s=result.video_duration_s,
        file_size_bytes=result.file_size_bytes,
        render_fingerprint=inputs.render_fingerprint,
    )

    report_export_event(
        asset,
        "export succeeded",
        cached=False,
        duration_ms=round(result.timings.total_s * 1000, 2),
        video_duration_s=result.video_duration_s,
        file_size_bytes=result.file_size_bytes,
        truncated=result.truncated,
    )
